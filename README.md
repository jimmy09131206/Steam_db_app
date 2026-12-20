# Steam 遊戲檢索與交易資料庫系統

資料庫系統期末專題：結合 MySQL 8.0（61.3 萬筆資料）、Flask API、Flet Android App 與 Gemini Text-to-SQL。

## 檔案說明
- `app.py`：Flask 後端 API、MySQL 連線池、ACID 交易、Trigger 與 AI 語意轉譯（含唯讀資安防火牆）
- `mobile_app.py`：Flet 跨平台前端介面（可打包為 Android APK）
- `requirements.txt`：專案所需 Python 套件
- `import_steam_dataset.py`：資料集前處理與匯入腳本（將原始 CSV 清理後寫入 MySQL 6 張資料表）

## 資料庫特色
- 6 張 3NF 正規化資料表（Users, Games, Tags, Game_Tags, User_Library, Reviews）
- B-Tree 複合索引加速查詢與 `AFTER INSERT` Trigger 自動維護均分
- 複合主鍵防止重複購買（ACID `ROLLBACK`）、複合唯一鍵防止重複評論
- `werkzeug` 密碼單向雜湊加密儲存



## 資料集說明
- 本倉庫不包含原始大型 CSV 檔案（已透過 `.gitignore` 排除，避免超過 GitHub 檔案大小限制）。
- 原始資料來源：https://www.kaggle.com/datasets/fronkongames/steam-games-dataset
- 使用方式：下載資料集 CSV 後，依 `import_steam_dataset.py` 內的路徑設定執行匯入。

## 免責聲明與授權說明
- 本專案僅供大學「資料庫系統」課程期末專題學習與展示使用，非商業用途。
- 專案名稱與介面風格參考自 Steam；「Steam」商標與相關權利皆歸 Valve Corporation 所有，本系統與其無任何隸屬或合作關係。
- 資料集版權與使用規範歸原資料集作者與發布平台所有，若有疑慮請透過原始來源連結檢視與下載。
