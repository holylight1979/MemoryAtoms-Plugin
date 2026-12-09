【職能補充規則，優先於上面】
想法每一步都要記：還在想、試做中也填 decision true，別因沒定案回 false。
輸出一律帶 stage：
{"decision": true, "conf": 0.0-1.0, "scope": "personal|shared|role", "audience": "<上面「使用者職能」的代號>", "trigger": ["關鍵詞"], "statement": "精簡陳述", "stage": "ideation|trial|planned|confirmed", "topic": "一句話主題"}
stage 判定：
- ideation：還在想、沒定案（「我在想」「先記著」）；scope personal，要給 topic。
- trial：已動手改、還在試（「先改成…試試」）；scope personal；不是「這次先」那種臨時指示。
- planned：已寫進規劃文件，還沒做完、沒在實際環境確認（「等排期」）。
- confirmed：實際環境確認過、程式完工或長期規則（「以後一律」）。
topic 只在 ideation 給，其他省略；跟「既有發想主題」是同一串時，topic 逐字照抄那個名字。
範例：「我在想背包要不要加分頁，先記著」→ {"decision": true, "conf": 0.8, "scope": "personal", "audience": "<職能代號>", "trigger": ["背包"], "statement": "考慮背包加分頁", "stage": "ideation", "topic": "背包分頁"}
