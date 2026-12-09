"""
indexer.py — 段落級 Atom 索引器

負責：
1. 發現所有 memory 層的 atom 檔案
2. 解析 atom 結構，切割成段落級 chunk
3. 用 embedding 模型轉成向量
4. 寫入 ChromaDB

支援雙後端：Ollama (qwen3-embedding) + sentence-transformers (bge-m3)
支援增量索引：比對 file_hash，只重新索引有變動的 atom
"""

import hashlib
import json
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# import wg_core for centralized path logic
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hooks"))
# lib.* 需本樹根在 sys.path，否則 `from lib.atom_locations`
# 直接 ModuleNotFoundError → service.py fire-and-forget spawn 秒崩 → 不寫 vector_ready.flag
# → 每個 consumer 全 no_flag short-circuit（語意召回/衝突偵測靜默死）
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ollama_client import get_client
from wg_core import CLAUDE_DIR, MEMORY_DIR, discover_memory_layers
# V5+ Session β: Failures layer 注入 + stems filter（對拍 lib/atom_locations）
from lib.atom_locations import (  # noqa: E402
    FAILURES_DIR, LEGACY_FAILURES_DIR, LEGACY_LOCAL_ATOMS_DIR, LOCAL_ATOMS_DIR, atom_search_roots,
    failures_atom_stems,
)
# 遙測欄位（last_used / read_hits / confirmations）住 <atom>.access.json sidecar，
# 統一經 lib.atom_access 讀取（.md frontmatter 不再攜帶這些欄位）
from lib.atom_access import read_access  # noqa: E402
from lib.atom_spec import EPISODIC_DIR_NAME  # noqa: E402
from lib.sensitive_gate import SECRET_DIR_NAME  # noqa: E402

COLLECTION_NAME = "atom_memory"

# Layer label 用於 Failures filter 觸發判斷
FAILURES_LAYER_LABEL = "extra:failures"
# Local realm atoms（memory/_local/ 階層：Tools/MemDev/World/Continuity/...；相容期另含舊址 _AIDocs/_atoms/）
LOCAL_ATOMS_LAYER_LABEL = "extra:local-atoms"

# Atom 檔案排除清單
SKIP_FILENAMES = {"MEMORY.md", "_CHANGELOG.md", "_CHANGELOG_ARCHIVE.md"}
SKIP_PREFIXES = ("SPEC_", "_")

# 不索引的 section
SKIP_SECTIONS = {"演化日誌"}

# 元資料行 pattern
META_RE = re.compile(r"^-\s+(\w[\w-]*):\s*(.+)$")


# ─── Atom Discovery ─────────────────────────────────────────────────────────


def _log(*args: Any, **kwargs: Any) -> None:
    """[indexer] 行的出口：開頭加 ISO 本地時間（含時區偏移，秒）。"""
    print(datetime.now().astimezone().isoformat(timespec="seconds"), *args, **kwargs)


def discover_layers(
    layer_filter: Optional[str] = None,
    include_distant: bool = False,
    additional_dirs: Optional[List[Dict[str, Any]]] = None,
) -> List[Tuple[str, Path, str]]:
    """Discover all memory layers. Returns [(layer_name, memory_dir, kind), ...].

    V4: 用 wg_paths.discover_v4_sublayers / discover_memory_layers，產生
    global + shared:{slug} / role:{slug}:{r} / personal:{slug}:{u} 子層。
    kind ∈ {"recursive","flat-legacy","extra"}：indexer 用來決定是否遞迴。
    """
    from wg_core import discover_all_project_memory_dirs, discover_v4_sublayers

    layers: List[Tuple[str, Path, str]] = []

    def _accept(label: str) -> bool:
        if not layer_filter or layer_filter == "all":
            return True
        if layer_filter == label:
            return True
        if layer_filter == "global":
            return label == "global"
        if layer_filter == "shared":
            return label.startswith("shared:")
        if layer_filter == "role":
            return label.startswith("role:")
        if layer_filter == "personal":
            return label.startswith("personal:")
        return False

    if _accept("global"):
        # 全域 atom 根走 lib.atom_locations.atom_search_roots() 單一來源：
        # memory/（global，遞迴已含 memory/Failures/<主題>/；底線開頭的夾含 memory/_local/ 照跳，不重複收）
        # + 舊址 _AIDocs/Failures/（尚未遷入的 feedback-*，存在才掛）
        # + 本地根 memory/_local/（local realm 階層目錄，遞迴掃描；本身是根、不受 `_` 前綴排除規則影響）
        # + 相容期的舊本地根 _AIDocs/_atoms/（存在才掛；與新根同一層、層內相對路徑不變，不用重嵌）
        for root in atom_search_roots():
            if root == MEMORY_DIR:
                layers.append(("global", MEMORY_DIR, "recursive"))
                # 本人跨專案 personal 層 memory/personal/<user>/：獨立 layer 標籤，
                # 不併入 global（global 對全員可見）；auto/ 與 `_` 前綴夾不是層。
                personal_root = MEMORY_DIR / "personal"
                if personal_root.is_dir():
                    for pd in sorted(personal_root.iterdir()):
                        if pd.is_dir() and pd.name != "auto" and not pd.name.startswith("_"):
                            layers.append((f"personal:global:{pd.name}", pd, "recursive"))
            elif root in (FAILURES_DIR, LEGACY_FAILURES_DIR):
                if root.is_dir():
                    layers.append((FAILURES_LAYER_LABEL, root, "recursive"))
            elif root in (LOCAL_ATOMS_DIR, LEGACY_LOCAL_ATOMS_DIR):
                if root.is_dir():
                    layers.append((LOCAL_ATOMS_LAYER_LABEL, root, "recursive"))
            elif root.is_dir():
                # atom_search_roots 未來新增根時仍進索引（label 依目錄名生成）
                layers.append((f"extra:{root.name.strip('_').lower()}", root, "recursive"))

    for slug, mem_dir in discover_all_project_memory_dirs():
        for label, path, kind in discover_v4_sublayers(slug, mem_dir):
            if _accept(label):
                layers.append((label, path, kind))

    # Additional atom directories (config-driven)：帶 kind 的是伺服器的 repo 複本（照客端同一套層名），沒帶的照舊 extra:<name>
    if additional_dirs:
        for entry in additional_dirs:
            name = entry.get("name", "extra")
            dir_path = Path(entry.get("path", ""))
            if not dir_path.is_dir():
                continue
            if entry.get("kind"):
                layers.extend(t for t in repo_layers(entry) if _accept(t[0]))
                continue
            label = f"extra:{name}"
            if not layer_filter or layer_filter in ("all", name, label):
                layers.append((label, dir_path, "extra"))

    return layers


# ─── 伺服器的 repo 複本：層名跟客端同一套 ─────────────────────────────────────
# 伺服器部署腳本寫入的 additional_atom_dirs 一筆 {name, path, kind, hash?, declared?, skip_files?}；客端設定不寫 kind，不走這段。
# 客端送來的層清單（global、shared:<hash>…）才對得上伺服器索引裡的層名；<hash> 是範圍宣告檔算的 8 碼專案代碼
# （lib/memory_scope.project_hash），沒宣告的 repo 用遠端網址雜湊前 8 碼（沒遠端才用 repo 名小寫）。
REPO_KINDS = ("root", "project", "org")
ORG_LAYER_LABEL = "org"
REPO_LOCAL_LABEL = "local"   # 根層 repo 複本的 memory/_local/（進了版控、只在 ~/.claude 有用的本地卡）
REPO_SCAN = "repo"   # 掃描種類：同 recursive（遞迴、跳底線開頭的夾），另外任何一層的 secret/ 都不收


def repo_layers(entry: Dict[str, Any]) -> List[Tuple[str, Path, str]]:
    """一筆帶 kind 的 additional_atom_dirs → [(層名, 目錄, 掃描種類)]。
      root    path＝repo 的 memory/：整棵一層 global（personal/ 與底線開頭的夾不算進 global），
              personal/<u>/ 各一層 personal:global:<u>（auto/ 與底線開頭的不是層），_local/ 一層 local
      project path＝repo 的 .claude/memory/：跟客端 discover_v4_sublayers 同一支，專案那段換成 hash
              （shared:<hash>、role:<hash>:<r>、personal:<hash>:<u>；根目錄的舊扁平卡與 failures/ 都算 shared）
      org     path＝組織層 repo 的 .claude/memory/：整棵一層 org
    kind 不認得、project 沒 hash：stderr 一行、這筆不收。"""
    from wg_core import discover_v4_sublayers

    kind = entry.get("kind")
    mem = Path(entry.get("path", ""))
    if kind == "root":
        out = [("global", mem, REPO_SCAN)]
        if (mem / "_local").is_dir():
            out.append((REPO_LOCAL_LABEL, mem / "_local", REPO_SCAN))
        personal_root = mem / "personal"
        if personal_root.is_dir():
            out += [(f"personal:global:{pd.name}", pd, REPO_SCAN) for pd in sorted(personal_root.iterdir())
                    if pd.is_dir() and pd.name != "auto" and not pd.name.startswith("_")]
        return out
    if kind == "org":
        return [(ORG_LAYER_LABEL, mem, REPO_SCAN)]
    if kind == "project" and entry.get("hash"):
        return [(label, path, REPO_SCAN if scan == "recursive" else scan)
                for label, path, scan in discover_v4_sublayers(str(entry["hash"]), mem)]
    _log(f"[indexer] additional_atom_dirs {entry.get('name')!r}: kind {kind!r} without a usable layer "
          f"(kinds {REPO_KINDS}; project needs hash), not indexed", file=sys.stderr)
    return []


def _entry_labels(entry: Dict[str, Any]) -> List[str]:
    """這筆 additional_atom_dirs 產出的層名（skip_files 對到這幾層）。"""
    if entry.get("kind"):
        return [label for label, _path, _scan in repo_layers(entry)]
    return [f"extra:{entry.get('name', 'extra')}"]


def undeclared_repos(additional_dirs: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """沒有範圍宣告檔的 repo 複本（照 repo 長相猜層；專案的 hash 是遠端網址雜湊前 8 碼，沒遠端才是 repo 名小寫）：/health 列給管理者看。"""
    out = []
    for entry in additional_dirs or []:
        if entry.get("kind") and entry.get("declared") is False:
            out.append({k: entry[k] for k in ("name", "kind", "hash") if k in entry})
    return out


def discover_atoms(
    layers: List[Tuple[str, Path, str]],
    include_distant: bool = False,
    additional_dirs: Optional[List[Dict[str, Any]]] = None,
) -> List[Tuple[str, Path, str]]:
    """Find all atom .md files. Returns [(layer_name, file_path, rel_path), ...].

    Layer 三元組 kind 控制掃描行為：
      - "flat-legacy"：只掃 mem_dir 直下 .md，不進子目錄
      - "recursive" / "extra"：遞迴 **/*.md（仍跳 _-prefixed 目錄）
    """
    atoms: List[Tuple[str, Path, str]] = []
    local_seen_rels: set = set()  # 本地層新舊兩根同相對路徑時只收先列的（新位置）那張

    extra_skip: Dict[str, set] = {}
    for entry in additional_dirs or []:
        for label in _entry_labels(entry):
            extra_skip.setdefault(label, set()).update(entry.get("skip_files", []))

    # Backward compat：若呼叫者傳的是 2-tuple list，補上 "recursive" kind
    norm_layers: List[Tuple[str, Path, str]] = []
    for item in layers:
        if len(item) == 2:
            norm_layers.append((item[0], item[1], "recursive"))
        else:
            norm_layers.append(item)

    # V5+: Failures layer 用 _atom_index.json stems 過濾參考文件
    failures_stems_cache: Optional[set] = None

    for layer_name, mem_dir, kind in norm_layers:
        layer_skip_files = extra_skip.get(layer_name, set())
        is_extra = layer_name.startswith("extra:")
        is_failures = (layer_name == FAILURES_LAYER_LABEL)
        if is_failures and failures_stems_cache is None:
            failures_stems_cache = failures_atom_stems()

        if kind == "flat-legacy":
            # 只掃直下 .md，避免重複索引 shared/roles/personal 子目錄
            iter_files = sorted(p for p in mem_dir.iterdir() if p.is_file() and p.suffix == ".md")
            for md_file in iter_files:
                if md_file.name in SKIP_FILENAMES:
                    continue
                if any(md_file.name.startswith(p) for p in SKIP_PREFIXES):
                    continue
                if md_file.stem in layer_skip_files:
                    continue
                rel = str(md_file.relative_to(mem_dir))
                atoms.append((layer_name, md_file, rel))
            continue

        # recursive / extra
        seen_paths: set = set()
        for md_file in sorted(mem_dir.glob("**/*.md")):
            if md_file in seen_paths:
                continue
            seen_paths.add(md_file)
            rel_parts = md_file.relative_to(mem_dir).parts
            if any(part.startswith("_") or part == EPISODIC_DIR_NAME for part in rel_parts[:-1]):
                continue  # 舊安裝留下的 episodic/ 不是卡：內容是當時的原話，不進索引
            if layer_name == "global" and rel_parts[:1] == ("personal",):
                continue  # 全域 personal 子夾走 personal:global:<user> 層，不進 global
            if (is_extra or kind == REPO_SCAN) and SECRET_DIR_NAME in rel_parts[:-1]:
                continue  # 伺服器拉下來的 repo 複本：進了版控的個人卡照收（本人選擇的），任何一層的 secret/ 都不送去算向量
            if layer_name.startswith("personal:") and rel_parts[0] == SECRET_DIR_NAME:
                continue  # 個人隱私敏感資訊不送去算向量（embedding 可能在別台主機）
            if md_file.name in SKIP_FILENAMES:
                continue
            if any(md_file.name.startswith(p) for p in SKIP_PREFIXES):
                continue
            if md_file.stem in layer_skip_files:
                continue
            # V5+ Failures: 僅索引 _atom_index.json 認可的 atom stems
            if is_failures and md_file.stem not in (failures_stems_cache or set()):
                continue
            rel = str(md_file.relative_to(mem_dir))
            if layer_name == LOCAL_ATOMS_LAYER_LABEL:
                if rel in local_seen_rels:
                    continue
                local_seen_rels.add(rel)
            atoms.append((layer_name, md_file, rel))

        if include_distant and not is_extra:
            # _distant 是平的 glob、不經上面的 secret 檢查；repo 複本的層另外擋 secret/
            distant_dir = mem_dir / "_distant"
            if distant_dir.is_dir():
                for sub in sorted(distant_dir.iterdir()):
                    if kind == REPO_SCAN and sub.name == SECRET_DIR_NAME:
                        continue
                    if sub.is_dir():
                        for md_file in sorted(sub.glob("*.md")):
                            rel = str(md_file.relative_to(mem_dir))
                            atoms.append((layer_name, md_file, rel))

    return atoms


# ─── Atom Parsing & Chunking ────────────────────────────────────────────────


def _default_scope_from_layer(layer: str) -> str:
    """舊 atom 無 Scope metadata 時，依所在 layer 推回預設 scope（SPEC §10）。

    - global      → "global"
    - shared:*    → "shared"
    - role:*:{r}  → "role:{r}"
    - personal:*:{u} → "personal:{u}"
    其他（extra:* 等）→ ""
    """
    if layer == "global":
        return "global"
    if layer.startswith("shared:"):
        return "shared"
    if layer.startswith("role:"):
        parts = layer.split(":")
        return f"role:{parts[-1]}" if len(parts) >= 3 else "shared"
    if layer.startswith("personal:"):
        parts = layer.split(":")
        return f"personal:{parts[-1]}" if len(parts) >= 3 else ""
    return ""


def file_hash(path: Path) -> str:
    """MD5 hash of file content for incremental indexing."""
    try:
        return hashlib.md5(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _norm_rel(p: Any) -> str:
    return str(p or "").replace("\\", "/")


def _incremental_unchanged(existing: Dict[str, Tuple[str, str]], key: str, fhash: str, rel_path: Any) -> bool:
    """增量索引可略過這顆 atom：內容雜湊與存的路徑都沒變。
    內容沒改、只搬了位置的 atom 也要重索引，否則向量庫的 file_path 一直指舊址。"""
    return existing.get(key) == (fhash, _norm_rel(rel_path))


def parse_and_chunk(
    layer_name: str, file_path: Path, rel_path: str
) -> List[Dict[str, Any]]:
    """Parse an atom file and return a list of chunks with metadata.

    Chunking strategy:
    - Skip metadata block and 演化日誌
    - Each top-level bullet (- ...) under ## sections becomes a chunk
    - Sub-bullets (indented) are merged into parent
    - Section headers (##/###) provide context
    """
    try:
        text = file_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []

    lines = text.splitlines()
    if not lines:
        return []

    # Extract metadata
    atom_name = file_path.stem
    title = ""
    confidence = ""
    atom_type = "semantic"
    tags_str = ""
    scope_meta = ""      # V4: "shared" | "role:{r}" | "personal:{u}" | "global"
    audience_meta = ""   # V4: 逗號分隔 role 列表
    author_meta = ""     # V4: 寫入者 user
    for line in lines:
        if line.startswith("# ") and not line.startswith("## "):
            title = line[2:].strip()
        m = META_RE.match(line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if key == "Confidence":
                # Extract [固]/[觀]/[臨]
                cm = re.search(r"\[(固|觀|臨)\]", val)
                confidence = f"[{cm.group(1)}]" if cm else val
            elif key == "Type":
                if val in ("semantic", "episodic", "procedural"):
                    atom_type = val
            elif key == "Tags":
                tags_str = val
            elif key == "Scope":
                scope_meta = val
            elif key == "Audience":
                audience_meta = val
            elif key == "Author":
                author_meta = val

    # 遙測欄位活訊號：讀 <atom>.access.json sidecar（lib.atom_access.read_access，
    # 缺檔/損毀回 defaults 不拋）。searcher 的 recency / confirm_score 排序因子靠這些值。
    access = read_access(file_path)
    last_used = str(access.get("last_used") or "")
    confirmations = int(access.get("confirmations") or 0)
    readhits = int(access.get("read_hits") or 0)

    fhash = file_hash(file_path)
    chunks: List[Dict[str, Any]] = []

    # State machine for parsing sections
    current_section = ""  # ## level
    current_subsection = ""  # ### level
    in_skip_section = False
    in_metadata = True  # Start in metadata block

    current_bullet_lines: List[str] = []
    current_bullet_start = 0

    def flush_bullet():
        nonlocal current_bullet_lines, current_bullet_start
        if current_bullet_lines:
            text_content = "\n".join(current_bullet_lines).strip()
            if text_content and len(text_content) > 5:  # Skip trivially short
                # Build section context
                section_ctx = current_section
                if current_subsection:
                    section_ctx = f"{current_section} > {current_subsection}"
                chunks.append({
                    "text": text_content,
                    "atom_name": atom_name,
                    "title": title,
                    "section": section_ctx or "未分類",
                    "confidence": confidence,
                    "file_path": rel_path,
                    "layer": layer_name,
                    "file_hash": fhash,
                    "line_number": current_bullet_start,
                    "last_used": last_used,
                    "confirmations": confirmations,
                    "readhits": readhits,
                    "atom_type": atom_type,
                    "tags": tags_str,
                    "scope": scope_meta,
                    "audience": audience_meta,
                    "author": author_meta,
                })
            current_bullet_lines = []

    for i, line in enumerate(lines, 1):
        stripped = line.strip()

        # Detect end of metadata block
        if in_metadata:
            if stripped.startswith("## "):
                in_metadata = False
                # fall through to section handling
            elif stripped == "" and i > 2:
                # Empty line after some content — might be end of metadata
                # but only if we've seen metadata lines
                continue
            elif META_RE.match(stripped) or stripped.startswith("# "):
                continue
            elif stripped == "---":
                continue
            else:
                if not stripped:
                    continue
                in_metadata = False
                # fall through

        # Section headers
        if stripped.startswith("## "):
            flush_bullet()
            section_name = stripped[3:].strip()
            if any(s in section_name for s in SKIP_SECTIONS):
                in_skip_section = True
                continue
            in_skip_section = False
            current_section = section_name
            current_subsection = ""
            continue

        if stripped.startswith("### "):
            flush_bullet()
            current_subsection = stripped[4:].strip()
            continue

        if in_skip_section:
            continue

        # Skip horizontal rules and table headers/separators
        if stripped == "---" or stripped.startswith("|"):
            continue

        # Top-level bullet = new chunk
        if line.startswith("- ") or (len(line) > 2 and line[0] == "-" and line[1] == " "):
            flush_bullet()
            current_bullet_lines = [stripped]
            current_bullet_start = i
        # Sub-bullet or continuation (indented)
        elif (line.startswith("  ") or line.startswith("\t")) and current_bullet_lines:
            current_bullet_lines.append(stripped)
        # Non-bullet text in a section (paragraph)
        elif stripped and current_section and not current_bullet_lines:
            # Treat standalone text as a chunk
            current_bullet_lines = [stripped]
            current_bullet_start = i

    flush_bullet()
    return chunks


# ─── Embedding Backends ─────────────────────────────────────────────────────


class OllamaEmbedder:
    """Embedding via dual-backend Ollama client."""

    def __init__(self):
        self._client = get_client()
        self._dimension: Optional[int] = None

    def is_available(self) -> bool:
        return self._client.is_available("embedding")

    def embed(self, texts: List[str], timeout: Optional[float] = None) -> List[List[float]]:
        """Embed a batch of texts via OllamaClient. timeout 不給＝ollama_client 的預設（建索引走這條）；搜尋查詢句由 searcher 給短的。"""
        embeddings = self._client.embed(texts) if timeout is None else self._client.embed(texts, timeout=timeout)
        if embeddings and self._dimension is None:
            self._dimension = len(embeddings[0])
        return embeddings

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            vecs = self.embed(["test"])
            if vecs:
                self._dimension = len(vecs[0])
        return self._dimension or 1024


class SentenceTransformerEmbedder:
    """Embedding via sentence-transformers (local GPU/CPU)."""

    def __init__(self, model_name: str = "BAAI/bge-m3"):
        self.model_name = model_name
        self._model = None
        self._dimension: Optional[int] = None

    def _load(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer
            self._model = SentenceTransformer(self.model_name)
            self._dimension = self._model.get_sentence_embedding_dimension()

    def is_available(self) -> bool:
        try:
            self._load()
            return True
        except Exception:
            return False

    def embed(self, texts: List[str]) -> List[List[float]]:
        self._load()
        embeddings = self._model.encode(texts, normalize_embeddings=True)
        return [e.tolist() for e in embeddings]

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            self._load()
        return self._dimension or 1024

    def unload(self):
        """Release GPU memory."""
        if self._model is not None:
            del self._model
            self._model = None
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except ImportError:
                pass


class NoEmbedderError(RuntimeError):
    """沒有可用的嵌入後端（Ollama 連不到、備援沒開或沒裝）：服務活著，只是搜不了、也建不了索引。
    service.py 把它回成 503（沒就緒），不當程式錯誤印 traceback；仍是 RuntimeError，接 RuntimeError 的呼叫端照舊。"""


def create_embedder(config: Dict[str, Any]) -> Any:
    """Create embedder based on config, with fallback.

    When fallback_backend is "none", skip sentence-transformers entirely.
    This prevents accidentally loading a multi-GB model.
    """
    backend = config.get("embedding_backend", "ollama")
    if backend == "ollama":
        emb = OllamaEmbedder()
        if emb.is_available():
            return emb
        # Fallback
        _log("[indexer] Ollama unavailable, checking fallback...", file=sys.stderr)

    # Respect fallback_backend: "none" — do NOT try sentence-transformers
    from config import DEFAULTS   # 缺鍵時的預設只認 config.py 那一份（load_config 合併用的同一張表）
    fb_backend = config.get("fallback_backend", DEFAULTS["fallback_backend"])
    if fb_backend in ("none", "None", "", None):
        raise NoEmbedderError(
            "No embedding backend available. Ollama is unreachable and "
            "fallback_backend is set to 'none'."
        )

    fb_model = config.get("fallback_model", DEFAULTS["fallback_model"])
    if fb_model in ("none", "None", "", None):
        raise NoEmbedderError(
            "No embedding backend available. Ollama is unreachable and "
            "fallback_model is set to 'none'."
        )

    emb = SentenceTransformerEmbedder(model_name=fb_model)
    if emb.is_available():
        return emb

    raise NoEmbedderError("No embedding backend available. Install Ollama or sentence-transformers.")


# ─── Embed Input（contextual prefix）─────────────────────────────────────────


def _embed_input(record: Dict[str, Any]) -> str:
    """Embed 輸入 = 一行脈絡前綴 + chunk 原文（contextual retrieval 廉價版，免 LLM）。

    前綴「{atom 標題} — {所屬層/domain}」直接由 frontmatter 標題與 layer/路徑組成，
    讓短 chunk 帶上出處語意、提升檢索命中。**只影響 embedding 輸入**；
    存進 DB 的 text 欄位維持原文不變。
    """
    title = record.get("title") or record.get("atom_name", "")
    layer = record.get("layer", "")
    if layer in (LOCAL_ATOMS_LAYER_LABEL, REPO_LOCAL_LABEL):
        # local realm：file_path 相對本地根（memory/_local/ 或相容期的 _AIDocs/_atoms/），父目錄鏈即 domain 階層（如 Tools、MemDev/x）
        domain = str(Path(record.get("file_path", "")).parent).replace("\\", "/")
        if domain and domain != ".":
            layer = f"local:{domain}"
    ctx = f"{title} — {layer}".strip(" —")
    text = record.get("text", "")
    return f"{ctx}\n{text}" if ctx else text


# ─── LanceDB Operations ──────────────────────────────────────────────────────


DB_DIR = CLAUDE_DIR / "memory" / "_vectordb"
TABLE_NAME = "atom_chunks"
# 每次刪列、加列都會多一個版本，舊版本的資料檔不會自己消失（實測積到 2,937 版、1.36 GB，壓完 285 MB）。
# 寫完索引後版本數過門檻就壓縮；保留最近一小時的版本，別的程序手上還開著的舊快照不會被清掉。
COMPACT_MIN_VERSIONS = 50
COMPACT_KEEP = timedelta(hours=1)
# 每輪增量索引加一個小資料塊（fragment）與一個增量向量索引；不合併的話查一次要開上百個索引檔（實測 176 塊時撞到開檔上限）。
# 小資料塊超過這個數就合併：每塊各帶自己的增量索引時 optimize 合不起來，要先重建向量索引成一份再 optimize。
COMPACT_MIN_SMALL_FRAGMENTS = 20


def _get_db():
    """Get LanceDB connection."""
    import lancedb
    DB_DIR.mkdir(parents=True, exist_ok=True)
    return lancedb.connect(str(DB_DIR))


def _cosine_similarity(a: List[float], b: List[float]) -> float:
    """Compute cosine similarity between two vectors."""
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(x * x for x in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def build_index(
    config: Dict[str, Any],
    incremental: bool = False,
    layer_filter: Optional[str] = None,
    verbose: bool = False,
) -> Dict[str, Any]:
    """Build or update the vector index. Returns stats dict."""
    import pyarrow as pa
    t0 = time.time()

    additional_dirs = config.get("additional_atom_dirs", [])
    layers = discover_layers(
        layer_filter=layer_filter,
        include_distant=config.get("index_distant", False),
        additional_dirs=additional_dirs,
    )
    atoms = discover_atoms(
        layers,
        include_distant=config.get("index_distant", False),
        additional_dirs=additional_dirs,
    )

    if verbose:
        _log(f"[indexer] Found {len(layers)} layers, {len(atoms)} atom files")

    embedder = create_embedder(config)
    if verbose:
        _log(f"[indexer] Using embedder: {embedder.__class__.__name__}")

    db = _get_db()

    # For incremental: load existing (hash, path)
    existing: Dict[str, Tuple[str, str]] = {}
    if incremental:
        try:
            table = db.open_table(TABLE_NAME)
            rows = (table.search().select(["layer", "atom_name", "file_hash", "file_path"])
                    .limit(table.count_rows()).to_list())
            for row in rows:
                key = f"{row.get('layer', '')}:{row.get('atom_name', '')}"
                existing[key] = (row.get("file_hash", ""), _norm_rel(row.get("file_path", "")))
        except Exception:
            pass

    # Collect all chunks
    records: List[Dict[str, Any]] = []
    skipped = 0
    total_chunks = 0

    for layer_name, file_path, rel_path in atoms:
        atom_name = file_path.stem
        fhash = file_hash(file_path)
        atom_key = f"{layer_name}:{atom_name}"

        if incremental and _incremental_unchanged(existing, atom_key, fhash, rel_path):
            skipped += 1
            continue

        chunks = parse_and_chunk(layer_name, file_path, rel_path)
        if verbose:
            print(f"  {atom_key}: {len(chunks)} chunks")

        for ci, chunk in enumerate(chunks):
            # V4: 舊 atom 缺 Scope → 依所在 layer 推預設（SPEC §10）
            chunk_scope = chunk.get("scope", "") or _default_scope_from_layer(chunk["layer"])
            records.append({
                "chunk_id": f"{layer_name}:{atom_name}:chunk_{ci}",
                "text": chunk["text"],
                "atom_name": chunk["atom_name"],
                "title": chunk.get("title", ""),
                "section": chunk["section"],
                "confidence": chunk["confidence"],
                "file_path": chunk["file_path"],
                "layer": chunk["layer"],
                "file_hash": chunk["file_hash"],
                "line_number": chunk["line_number"],
                "last_used": chunk.get("last_used", ""),
                "confirmations": chunk.get("confirmations", 0),
                "readhits": chunk.get("readhits", 0),
                "atom_type": chunk.get("atom_type", "semantic"),
                "tags": chunk.get("tags", ""),
                "scope": chunk_scope,
                "audience": chunk.get("audience", ""),
                "author": chunk.get("author", "") or "unknown",
            })
            total_chunks += 1

    # Embed all texts（輸入帶 contextual prefix；DB text 欄位仍存原文）
    if records:
        texts = [_embed_input(r) for r in records]
        if verbose:
            _log(f"[indexer] Embedding {len(texts)} chunks...")
        import numpy as np
        batch_size = 16
        # 每段向量一到手就存成 float32 陣列（表裡本來就存 float32）：存成 Python float 串列時一個數字佔 32 位元組，
        # 1.4 萬段 × 4096 維就是 1.9 GB；float32 陣列是 4 位元組，同樣的量 0.23 GB
        all_vecs: List[Any] = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i:i + batch_size]
            for attempt in range(3):
                try:
                    vecs = embedder.embed(batch)
                    all_vecs.extend(np.asarray(v, dtype=np.float32) for v in vecs)
                    break
                except Exception as e:
                    if attempt < 2:
                        if verbose:
                            _log(f"[indexer] Batch {i//batch_size} retry {attempt+1}: {e}")
                        time.sleep(2)
                    else:
                        raise RuntimeError(f"Embedding batch {i//batch_size} failed after 3 retries: {e}")
            if verbose and (i // batch_size) % 20 == 0:
                _log(f"[indexer] Progress: {min(i + batch_size, len(texts))}/{len(texts)}")

        for i, rec in enumerate(records):
            rec["vector"] = all_vecs[i]

    # Write to LanceDB
    if records:
        _write_records(db, records, incremental)

    elif not incremental:
        # No records and full rebuild → create empty-ish table or skip
        pass

    # 增量索引順帶清 stale：discover 已產出全量 atom 清單，據此把已刪/改名 atom 的
    # 殘留 chunk 一併移除（單次 2 欄位掃描，成本輕）。layer_filter 限定時跳過，
    # 避免把未掃描的層誤判 stale 而整層誤刪。
    stale_stats: Optional[Dict[str, Any]] = None
    if incremental and layer_filter in (None, "all"):
        try:
            table = db.open_table(TABLE_NAME)
            current_keys = {(ln, fp.stem) for ln, fp, _rp in atoms}
            stale_stats = _delete_stale_keys(table, current_keys, verbose=verbose)
        except Exception as e:
            # fail-open 但浮訊號（可觀測性鐵律：降級不阻斷但要告知）
            _log(f"[indexer] incremental stale cleanup skipped: {e}", file=sys.stderr)

    compaction = _compact_db_table(db)

    elapsed = time.time() - t0
    stats = {
        "atoms_found": len(atoms),
        "atoms_indexed": len(atoms) - skipped,
        "atoms_skipped": skipped,
        "total_chunks": total_chunks,
        "layers": len(layers),
        "elapsed_seconds": round(elapsed, 2),
        "incremental": incremental,
        "embedder": embedder.__class__.__name__,
    }
    if stale_stats is not None:
        stats["stale_cleanup"] = stale_stats
    if compaction is not None:
        stats["compaction"] = compaction

    if verbose:
        _log(f"[indexer] Done: {total_chunks} chunks from {len(atoms) - skipped} atoms in {elapsed:.1f}s")

    return stats


def _write_records(db, records: List[Dict[str, Any]], incremental: bool) -> None:
    """記錄落 LanceDB。增量：表不存在才建表；表存在就刪改過的 atom 再 add，
    其間任何例外 stderr 一行後 raise——不得退成 overwrite 整表（會把其他層全部清掉且無人知）。"""
    if not incremental or TABLE_NAME not in db.table_names():
        db.create_table(TABLE_NAME, records, mode="overwrite")
        return
    try:
        table = db.open_table(TABLE_NAME)
        changed_atoms = {(r["layer"], r["atom_name"]) for r in records}
        for layer_val, atom_val in changed_atoms:
            _delete_atom_rows(table, layer_val, atom_val)
        table.add(records)
    except Exception as e:
        _log(f"[indexer] incremental write failed ({type(e).__name__}: {e}); table kept, no overwrite",
              file=sys.stderr)
        raise


def _table_shape(table) -> Optional[Dict[str, int]]:
    """表的資料塊與索引數 {"fragments", "small_fragments", "indices"}；這版 LanceDB 沒有 table.stats() 回 None。"""
    stats_fn = getattr(table, "stats", None)
    if stats_fn is None:
        return None
    s = stats_fn()
    frag = s.get("fragment_stats") or {}
    if "num_small_fragments" not in frag:
        return None
    return {"fragments": frag.get("num_fragments", 0), "small_fragments": frag["num_small_fragments"],
            "indices": s.get("num_indices", 0)}


def _compact_if_needed(table, min_versions: int = COMPACT_MIN_VERSIONS,
                       keep: timedelta = COMPACT_KEEP,
                       min_small_fragments: int = COMPACT_MIN_SMALL_FRAGMENTS) -> Dict[str, Any]:
    """小資料塊數 > min_small_fragments、或版本數 ≥ min_versions 就合併資料檔並清掉比 keep 舊的版本。
    向量索引若已裂成多份增量，先照原種類與距離重建成一份（不然各塊各有索引，optimize 合不起來）。
    拿不到資料塊統計（舊版 LanceDB）只看版本數，stderr 記一行。合併前後的資料塊數與索引數記 stderr 一行（索引日誌）。
    不刪「沒被任何版本引用、又還新」的檔（delete_unverified 維持 False）：那可能是別的程序寫到一半的。
    失敗 stderr 一行、回 error，不往外丟（建索引本身已完成，壓縮只是收尾）。"""
    try:
        before = len(table.list_versions())
        shape = _table_shape(table)
        if shape is None:
            _log("[indexer] table.stats() has no fragment stats; compaction decided by version count only",
                  file=sys.stderr)
        small = shape["small_fragments"] if shape else None
        if before < min_versions and (small is None or small <= min_small_fragments):
            return {"skipped": True, "versions": before, "small_fragments": small}
        t0 = time.time()
        rebuilt = False
        if small is not None and small > min_small_fragments:
            current = _vector_index(table)
            ix = table.index_stats(current.name) if current is not None else None
            if ix is not None and (ix.num_indices or 0) > 1:
                table.create_index(metric=ix.distance_type, index_type=ix.index_type,
                                   vector_column_name="vector", replace=True)
                rebuilt = True
        table.optimize(cleanup_older_than=keep, delete_unverified=False)
        after = _table_shape(table)
        result = {"skipped": False, "versions_before": before, "versions_after": len(table.list_versions()),
                  "index_rebuilt": rebuilt, "seconds": round(time.time() - t0, 2)}
        if shape and after:
            result["shape_before"], result["shape_after"] = shape, after
            _log(f"[indexer] compacted: fragments {shape['fragments']}->{after['fragments']}"
                  f" (small {shape['small_fragments']}->{after['small_fragments']}),"
                  f" indices {shape['indices']}->{after['indices']}, versions {before}->{result['versions_after']},"
                  f" index rebuilt={rebuilt}, {result['seconds']}s", file=sys.stderr)
        return result
    except Exception as e:
        _log(f"[indexer] compaction skipped: {type(e).__name__}: {e}", file=sys.stderr)
        return {"error": f"{type(e).__name__}: {e}"}


def _compact_db_table(db) -> Optional[Dict[str, Any]]:
    """表存在才壓縮；表不存在（從沒建過索引）回 None。"""
    try:
        if TABLE_NAME not in db.table_names():
            return None
        table = db.open_table(TABLE_NAME)
    except Exception as e:
        _log(f"[indexer] compaction skipped: {type(e).__name__}: {e}", file=sys.stderr)
        return {"error": f"{type(e).__name__}: {e}"}
    return _compact_if_needed(table)


# 向量索引（近似比對）：設定 vector_search.ann_index 有寫才建；伺服器部署寫 IVF_HNSW_SQ（實測比對 0.089→0.020 秒、
# top-8 召回 1.000）；IVF_PQ 預設參數召回掉到 0.79，不收。客端沒寫這個鍵＝不建，照舊逐筆比。
ANN_INDEX_KINDS = ("IVF_HNSW_SQ",)


def _vector_index(table) -> Optional[Any]:
    """表上 vector 欄的那個索引（IndexConfig）；沒有回 None。"""
    return next((ix for ix in table.list_indices() if list(ix.columns) == ["vector"]), None)


def ensure_ann_index(kind: Optional[str]) -> Optional[Dict[str, Any]]:
    """寫完索引後呼叫：kind 沒給回 None、什麼都不做。表上沒有這種索引（或種類不對）→ 建一次（replace，用全部列訓練）；
    已有同種索引但有增量加進來、還沒進索引的列 → optimize 併進去（不重練）；都進了就不動。失敗只在 stderr 記一行、回 {"error"}：查詢照常，沒進索引的列
    LanceDB 自己逐筆比。"""
    if not kind:
        return None
    if kind not in ANN_INDEX_KINDS:
        _log(f"[indexer] ann_index {kind!r} not supported (only {', '.join(ANN_INDEX_KINDS)}); searching without an index",
              file=sys.stderr)
        return {"error": f"unsupported kind {kind}"}
    try:
        db = _get_db()
        if TABLE_NAME not in db.table_names():
            return {"kind": kind, "built": False, "reason": "no table"}
        table = db.open_table(TABLE_NAME)
        current = _vector_index(table)
        stats = table.index_stats(current.name) if current is not None else None
        if stats is not None and stats.index_type == kind and not stats.num_unindexed_rows:
            return {"kind": kind, "built": False, "reason": "up to date"}
        t0 = time.time()
        if stats is not None and stats.index_type == kind:
            # 已有同種索引、只是有新列：optimize 把新列併進既有索引（不重練），順便清舊版本
            table.optimize(cleanup_older_than=COMPACT_KEEP, delete_unverified=False)
            return {"kind": kind, "built": False, "optimized": True, "seconds": round(time.time() - t0, 2)}
        table.create_index(metric="cosine", index_type=kind, vector_column_name="vector", replace=True)
        return {"kind": kind, "built": True, "seconds": round(time.time() - t0, 2)}
    except Exception as e:  # noqa: BLE001  建不起來不擋索引本身：查詢照暴力比
        _log(f"[indexer] ann index {kind} not built ({type(e).__name__}: {e}); searches fall back to brute force",
              file=sys.stderr)
        return {"error": f"{type(e).__name__}: {e}"}


def index_view() -> Dict[str, Any]:
    """向量庫概況：{"layers": {層名: 卡數}, "index": {"exists", "kind", "unindexed_rows"}}。讀一次表（只取兩欄），
    服務在開機與每次寫完索引後呼叫、存在記憶體給 /health。表不在＝都空。"""
    empty_index = {"exists": False, "kind": None, "unindexed_rows": None}
    db = _get_db()
    if TABLE_NAME not in db.table_names():
        return {"layers": {}, "index": empty_index}
    table = db.open_table(TABLE_NAME)
    rows = table.search().select(["layer", "atom_name"]).limit(max(1, table.count_rows())).to_list()
    cards: Dict[str, set] = {}
    for row in rows:
        cards.setdefault(row.get("layer", ""), set()).add(row.get("atom_name", ""))
    current = _vector_index(table)
    if current is None:
        return {"layers": {k: len(v) for k, v in sorted(cards.items())}, "index": empty_index}
    stats = table.index_stats(current.name)
    return {"layers": {k: len(v) for k, v in sorted(cards.items())},
            "index": {"exists": True, "kind": stats.index_type, "unindexed_rows": stats.num_unindexed_rows}}


def _delete_atom_rows(table, layer_val: str, atom_val: str) -> int:
    """刪掉一顆 atom 在 table 的全部 chunk，回傳實際刪除列數。

    layer 與 atom_name 必須分開傳：layer 標籤本身含冒號（shared:c--proj、
    extra:failures…），合成 "layer:atom" 字串再拆會拆錯位、述詞永遠比不中。
    刪除數用 count_rows 前後差算，不用「預期數」——LanceDB 述詞沒命中也會
    靜默成功。
    """
    layer_q = layer_val.replace("'", "''")
    atom_q = atom_val.replace("'", "''")
    before = table.count_rows()
    table.delete(f"layer = '{layer_q}' AND atom_name = '{atom_q}'")
    return before - table.count_rows()


def _delete_stale_keys(
    table,
    current_keys: set,
    verbose: bool = False,
) -> Dict[str, Any]:
    """刪掉 table 中 (layer, atom_name) 不在 current_keys 的殘留 chunk。

    current_keys 是 (layer, atom_name) tuple 集合。
    cleanup_stale_chunks（CLI 全清）與 build_index 增量順帶清理共用的核心。
    """
    total = table.count_rows()
    rows = table.search().select(["layer", "atom_name"]).limit(total).to_list()

    db_keys: Dict[Tuple[str, str], int] = {}
    for r in rows:
        k = (r.get("layer", ""), r.get("atom_name", ""))
        db_keys[k] = db_keys.get(k, 0) + 1

    stale = [k for k in db_keys if k not in current_keys]
    deleted_chunks = 0
    failed = 0
    for layer_val, atom_val in stale:
        try:
            n = _delete_atom_rows(table, layer_val, atom_val)
            deleted_chunks += n
            if verbose:
                print(f"  cleanup: removed {layer_val}:{atom_val} ({n} chunks)")
        except Exception as e:
            failed += 1
            if verbose:
                print(f"  cleanup: failed {layer_val}:{atom_val}: {e}")

    return {
        "db_atoms_before": len(db_keys),
        "deleted_atoms": len(stale) - failed,
        "deleted_chunks": deleted_chunks,
        "failed_atoms": failed,
    }


def cleanup_stale_chunks(
    config: Dict[str, Any],
    verbose: bool = False,
) -> Dict[str, Any]:
    """Delete chunks for atoms that no longer exist on disk.

    Iterates DB rows, builds set of orphan (layer, atom_name) tuples
    by comparing against current discover_atoms() result. Deletes those rows.
    """
    additional_dirs = config.get("additional_atom_dirs", [])
    layers = discover_layers(
        layer_filter=None,
        include_distant=config.get("index_distant", False),
        additional_dirs=additional_dirs,
    )
    current = discover_atoms(
        layers,
        include_distant=config.get("index_distant", False),
        additional_dirs=additional_dirs,
    )
    current_keys = {(ln, fp.stem) for ln, fp, _rp in current}

    try:
        db = _get_db()
        table = db.open_table(TABLE_NAME)
    except Exception as e:
        return {"error": str(e), "deleted_atoms": 0, "deleted_chunks": 0}

    stats = _delete_stale_keys(table, current_keys, verbose=verbose)
    stats["current_atoms"] = len(current_keys)
    stats["compaction"] = _compact_if_needed(table)
    if verbose:
        print(f"[cleanup] stale={stats['deleted_atoms']} atoms, "
              f"{stats['deleted_chunks']} chunks removed")
    return stats


def get_index_status(config: Dict[str, Any]) -> Dict[str, Any]:
    """Get current index status."""
    try:
        db = _get_db()
        table = db.open_table(TABLE_NAME)
        total = table.count_rows()
        # Use to_list() with select to avoid pandas dependency
        rows = table.search().select(["atom_name", "layer"]).limit(total).to_list()
        atoms = set()
        layer_set = set()
        for row in rows:
            atoms.add(f"{row.get('layer', '')}:{row.get('atom_name', '')}")
            layer_set.add(row.get("layer", ""))

        return {
            "total_chunks": total,
            "unique_atoms": len(atoms),
            "layers": sorted(layer_set),
            "table": TABLE_NAME,
            "db_path": str(DB_DIR),
        }
    except Exception as e:
        return {"error": str(e), "total_chunks": 0}


def search_vectors(
    query_vec: List[float],
    top_k: int = 10,
    layer_filter: Optional[str] = None,
    layer_clause: Optional[str] = None,
    raise_errors: bool = False,
) -> List[Dict[str, Any]]:
    """Search LanceDB table by vector. Returns list of dicts with _distance.

    `layer_clause`（V4）優先於 `layer_filter`：呼叫者已組好 SQL 字串（例如
    role filter combo）就直接傳，搜尋端不再二次解析。
    raise_errors：True 時查詢出錯往上丟（記憶伺服器 POST /search 要回 vector_error 讓客端退關鍵字）；
    預設 False＝吞掉回空清單（本機服務其他路維持舊行為）。
    """
    try:
        db = _get_db()
        table = db.open_table(TABLE_NAME)
        q = table.search(query_vec).limit(top_k).metric("cosine")

        if layer_clause:
            q = q.where(layer_clause)
        elif layer_filter and layer_filter not in ("all", None):
            safe_filter = layer_filter.replace("'", "''")
            if layer_filter == "global":
                q = q.where("layer = 'global'")
            elif layer_filter.startswith("project:"):
                # Legacy V3 label；V4 已淘汰但保留讀相容（index 中若仍有殘餘）
                q = q.where(f"layer = '{safe_filter}'")
            elif layer_filter == "shared":
                q = q.where("layer LIKE 'shared:%'")
            elif layer_filter == "role":
                q = q.where("layer LIKE 'role:%'")
            elif layer_filter == "personal":
                q = q.where("layer LIKE 'personal:%'")
            elif layer_filter.startswith("shared:") or layer_filter.startswith("role:") or layer_filter.startswith("personal:"):
                q = q.where(f"layer = '{safe_filter}'")
        results = q.to_list()
        return results
    except Exception:
        if raise_errors:
            raise
        return []


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):   # 卡名含 cp950 外字時印不出會整支炸掉（實例：鬪）；輸出一律 utf-8、印不出的字用替代字
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    import argparse
    from config import load_config

    ap = argparse.ArgumentParser()
    ap.add_argument("--incremental", action="store_true")
    ap.add_argument("--cleanup-stale", action="store_true",
                    help="delete chunks for atoms no longer on disk")
    ap.add_argument("--verbose", action="store_true", default=True)
    args = ap.parse_args()

    cfg = load_config()
    if args.cleanup_stale:
        stats = cleanup_stale_chunks(cfg, verbose=args.verbose)
    else:
        stats = build_index(cfg, incremental=args.incremental, verbose=args.verbose)
    print(json.dumps(stats, indent=2, ensure_ascii=False))
