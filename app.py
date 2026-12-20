import os
import re
import time
from flask import Flask, jsonify, request
from google import genai
import mysql.connector
from mysql.connector import pooling
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)

# 1. 請填入你安裝 MySQL 時設定的 root 密碼 及其他資訊
DB_CONFIG = {
    "host": "127.0.0.1",
    "user": "root",
    "password": "你的資料庫密碼",
    "database": "steam_db",
}

# 2. 請填入你的 Gemini API Key
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "你的Gemini_API_Key")

db_pool = pooling.MySQLConnectionPool(
    pool_name="steam_pool",
    pool_size=8,
    **DB_CONFIG,
)


def get_db():
    return db_pool.get_connection()


# 啟動時自動執行：密碼欄位遷移、評論唯一鍵防護、價格檢查、統計快取、Trigger 與索引建置
def bootstrap_database():
    try:
        conn = get_db()
        cursor = conn.cursor()

        # 0. 檢查 Users 表是否有 password_hash 欄位，若無則自動建立並為舊帳號設定預設密碼（@前文字）
        cursor.execute("""
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = 'steam_db' AND TABLE_NAME = 'Users' AND COLUMN_NAME = 'password_hash'
        """)
        if cursor.fetchone()[0] == 0:
            cursor.execute(
                "ALTER TABLE Users ADD COLUMN password_hash VARCHAR(255) NULL"
            )
            conn.commit()

        cursor.execute(
            "SELECT user_id, email FROM Users WHERE password_hash IS NULL OR password_hash = ''"
        )
        unmigrated_users = cursor.fetchall()
        if unmigrated_users:
            for uid, email in unmigrated_users:
                default_pw = (email or "1234").split("@")[0]
                pw_hash = generate_password_hash(default_pw)
                cursor.execute(
                    "UPDATE Users SET password_hash = %s WHERE user_id = %s",
                    (pw_hash, uid),
                )
            conn.commit()
            print(
                f"✅ 已為 {len(unmigrated_users)} 位現有使用者設定預設密碼（Email @ 前文字）！"
            )

        # 0.5 清理 Reviews 既有重複評論，並建立 (user_id, game_id) 複合唯一鍵防止一人重複評論
        cursor.execute("""
            SELECT COUNT(*) FROM information_schema.STATISTICS
            WHERE TABLE_SCHEMA = 'steam_db' AND TABLE_NAME = 'Reviews' AND INDEX_NAME = 'uq_user_game_review'
        """)
        if cursor.fetchone()[0] == 0:
            cursor.execute("""
                DELETE r1 FROM Reviews r1
                INNER JOIN Reviews r2
                WHERE r1.review_id < r2.review_id
                  AND r1.user_id = r2.user_id
                  AND r1.game_id = r2.game_id
            """)
            deleted_dups = cursor.rowcount
            conn.commit()

            cursor.execute(
                "ALTER TABLE Reviews ADD UNIQUE INDEX uq_user_game_review (user_id, game_id)"
            )
            conn.commit()

            if deleted_dups > 0:
                cursor.execute("""
                    UPDATE Games g
                    LEFT JOIN (
                        SELECT game_id, ROUND(AVG(rating), 2) AS avg_r, COUNT(*) AS cnt
                        FROM Reviews
                        GROUP BY game_id
                    ) r ON g.game_id = r.game_id
                    SET g.avg_rating = COALESCE(r.avg_r, 0.00),
                        g.review_count = COALESCE(r.cnt, 0)
                """)
                conn.commit()
            print(
                f"✅ 已建立 Reviews 複合唯一鍵 uq_user_game_review（清理了 {deleted_dups} 筆重複測試評論）！"
            )

        # 1. 確保真實價格帶
        cursor.execute("SELECT MAX(price) FROM Games")
        max_p = cursor.fetchone()[0]
        if max_p is not None and max_p == 0:
            cursor.execute("""
                UPDATE Games
                SET price = CASE (game_id % 13)
                    WHEN 0 THEN 0
                    WHEN 1 THEN 0
                    WHEN 2 THEN 99
                    WHEN 3 THEN 150
                    WHEN 4 THEN 199
                    WHEN 5 THEN 268
                    WHEN 6 THEN 328
                    WHEN 7 THEN 398
                    WHEN 8 THEN 480
                    WHEN 9 THEN 590
                    WHEN 10 THEN 790
                    WHEN 11 THEN 1090
                    ELSE 1490
                END
            """)
            conn.commit()

        # 2. 評價統計快取欄位
        cursor.execute("""
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = 'steam_db' AND TABLE_NAME = 'Games' AND COLUMN_NAME = 'avg_rating'
        """)
        if cursor.fetchone()[0] == 0:
            cursor.execute("""
                ALTER TABLE Games
                ADD COLUMN avg_rating DECIMAL(3,2) DEFAULT 0.00,
                ADD COLUMN review_count INT DEFAULT 0
            """)
            cursor.execute("""
                UPDATE Games g
                LEFT JOIN (
                    SELECT game_id, ROUND(AVG(rating), 2) AS avg_r, COUNT(*) AS cnt
                    FROM Reviews
                    GROUP BY game_id
                ) r ON g.game_id = r.game_id
                SET g.avg_rating = COALESCE(r.avg_r, 0.00),
                    g.review_count = COALESCE(r.cnt, 0)
            """)
            conn.commit()

        # 3. MySQL Trigger 自動維護評分
        try:
            cursor.execute("DROP TRIGGER IF EXISTS trg_after_review_insert")
            cursor.execute("""
                CREATE TRIGGER trg_after_review_insert
                AFTER INSERT ON Reviews
                FOR EACH ROW
                BEGIN
                    UPDATE Games
                    SET review_count = (SELECT COUNT(*) FROM Reviews WHERE game_id = NEW.game_id),
                        avg_rating = (SELECT ROUND(COALESCE(AVG(rating), 0), 2) FROM Reviews WHERE game_id = NEW.game_id)
                    WHERE game_id = NEW.game_id;
                END
            """)
            conn.commit()
        except Exception:
            pass

        # 4. 加速索引
        indexes = [
            (
                "idx_games_release_date",
                "CREATE INDEX idx_games_release_date ON Games(release_date)",
            ),
            (
                "idx_games_pop",
                "CREATE INDEX idx_games_pop ON Games(review_count DESC, avg_rating DESC, price)",
            ),
            (
                "idx_games_rating",
                "CREATE INDEX idx_games_rating ON Games(avg_rating DESC, review_count DESC, price)",
            ),
        ]
        for idx_name, ddl in indexes:
            cursor.execute(
                """
                SELECT COUNT(*) FROM information_schema.STATISTICS
                WHERE TABLE_SCHEMA = 'steam_db' AND TABLE_NAME = 'Games' AND INDEX_NAME = %s
            """,
                (idx_name,),
            )
            if cursor.fetchone()[0] == 0:
                cursor.execute(ddl)
                conn.commit()

        cursor.close()
        conn.close()
        print("🚀 資料庫索引、帳號密碼驗證、單次評論防護與 AI 檢索全部就緒！")
    except Exception as e:
        print(f"初始化檢查訊息: {e}")


# 1A. 帳號（Email 或使用者名稱）+ 密碼登入
@app.route("/api/login", methods=["POST"])
def login_user():
    data = request.json or {}
    account = str(data.get("account", "")).strip()
    password = str(data.get("password", ""))

    if not account or not password:
        return (
            jsonify({"success": False, "message": "請輸入帳號與密碼！"}),
            400,
        )

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute(
        """
        SELECT user_id, username, email, password_hash
        FROM Users
        WHERE LOWER(email) = LOWER(%s) OR LOWER(username) = LOWER(%s)
        LIMIT 1
    """,
        (account, account),
    )
    user = cursor.fetchone()
    cursor.close()
    conn.close()

    if not user:
        return (
            jsonify({
                "success": False,
                "message": "找不到此帳號，請確認輸入是否正確或先註冊新帳號！",
            }),
            401,
        )

    stored_hash = user.get("password_hash") or ""
    if not stored_hash or not check_password_hash(stored_hash, password):
        return (
            jsonify({
                "success": False,
                "message": "密碼錯誤！（舊帳號預設密碼為信箱 @ 前面的英文數字）",
            }),
            401,
        )

    return jsonify({
        "success": True,
        "user": {
            "user_id": user["user_id"],
            "username": user["username"],
            "email": user["email"],
        },
    })


# 1B. 新使用者註冊
@app.route("/api/register", methods=["POST"])
def register_user():
    data = request.json or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    custom_username = str(data.get("username", "")).strip()

    if not email or "@" not in email:
        return (
            jsonify({"success": False, "message": "請輸入有效的 Email 格式！"}),
            400,
        )

    if len(password) < 4:
        return (
            jsonify({"success": False, "message": "密碼長度至少需要 4 個字元！"}),
            400,
        )

    username = (custom_username or email.split("@")[0])[:45]

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT user_id FROM Users WHERE email = %s", (email,))
    if cursor.fetchone():
        cursor.close()
        conn.close()
        return (
            jsonify({
                "success": False,
                "message": "此 Email 已經註冊過了，請直接切換至「會員登入」！",
            }),
            409,
        )

    pw_hash = generate_password_hash(password)
    cursor.execute(
        "INSERT INTO Users (username, email, password_hash) VALUES (%s, %s, %s)",
        (username, email, pw_hash),
    )
    conn.commit()
    new_id = cursor.lastrowid
    cursor.close()
    conn.close()

    return jsonify({
        "success": True,
        "user": {"user_id": new_id, "username": username, "email": email},
    })


# 2. 取得標籤選單
@app.route("/api/tags", methods=["GET"])
def get_tags():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    chinese_priority = [
        "動作",
        "RPG",
        "休閒",
        "模擬",
        "策略",
        "冒險",
        "獨立",
        "射擊",
        "生存",
        "恐怖",
        "競速",
        "解謎",
        "開放世界",
        "多人連線",
        "單人",
    ]
    cursor.execute("""
        SELECT t.tag_name, COUNT(gt.game_id) AS game_count
        FROM Tags t
        JOIN Game_Tags gt ON t.tag_id = gt.tag_id
        GROUP BY t.tag_id, t.tag_name
        ORDER BY game_count DESC
        LIMIT 40
    """)
    rows = cursor.fetchall()
    cursor.close()
    conn.close()

    all_names = [r["tag_name"] for r in rows]
    ordered = [t for t in chinese_priority if t in all_names] + [
        t for t in all_names if t not in chinese_priority
    ]
    return jsonify({"tags": ordered})


# 3. 傳統多條件複合檢索
@app.route("/api/games", methods=["GET"])
def search_games():
    raw_tags = request.args.get("tags", "").strip()
    tag_list = list(
        dict.fromkeys([t.strip() for t in raw_tags.split(",") if t.strip()])
    )

    max_price = int(request.args.get("max_price", 1500))
    sort_by = request.args.get("sort", "popular")
    user_id = int(request.args.get("user_id", 1))
    paid_only = request.args.get("paid_only", "1") == "1"
    page = max(1, int(request.args.get("page", 1)))
    page_size = int(request.args.get("page_size", 20))
    offset = (page - 1) * page_size

    order_map = {
        "popular": "g.review_count DESC, g.avg_rating DESC, g.price ASC",
        "release_desc": "g.release_date DESC, g.game_id DESC",
        "release_asc": "g.release_date ASC, g.game_id ASC",
        "price_asc": "g.price ASC, g.avg_rating DESC",
        "price_desc": "g.price DESC, g.avg_rating DESC",
        "rating_desc": "g.avg_rating DESC, g.review_count DESC",
    }
    order_clause = order_map.get(sort_by, order_map["popular"])
    paid_filter = "AND g.price > 0" if paid_only else ""

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    t0 = time.perf_counter()

    if len(tag_list) == 1:
        single_tag = tag_list[0]
        count_sql = f"""
            SELECT COUNT(*) AS total_count
            FROM Tags t
            JOIN Game_Tags gt ON t.tag_id = gt.tag_id
            JOIN Games g ON gt.game_id = g.game_id
            WHERE t.tag_name = %s AND g.price <= %s {paid_filter}
        """
        cursor.execute(count_sql, (single_tag, max_price))
        total_count = cursor.fetchone()["total_count"]
        total_pages = max(1, (total_count + page_size - 1) // page_size)

        sql = f"""
            SELECT 
                g.game_id,
                g.title,
                g.price,
                g.developer,
                DATE_FORMAT(g.release_date, '%Y-%m-%d') AS release_date,
                g.avg_rating,
                g.review_count,
                CASE WHEN ul.user_id IS NOT NULL THEN 1 ELSE 0 END AS is_owned
            FROM Tags t
            JOIN Game_Tags gt ON t.tag_id = gt.tag_id
            JOIN Games g ON gt.game_id = g.game_id
            LEFT JOIN User_Library ul ON g.game_id = ul.game_id AND ul.user_id = %s
            WHERE t.tag_name = %s AND g.price <= %s {paid_filter}
            ORDER BY {order_clause}
            LIMIT %s OFFSET %s
        """
        cursor.execute(sql, (user_id, single_tag, max_price, page_size, offset))
        games = cursor.fetchall()

    elif len(tag_list) > 1:
        placeholders = ", ".join(["%s"] * len(tag_list))
        count_sql = f"""
            SELECT COUNT(*) AS total_count
            FROM (
                SELECT gt.game_id
                FROM Tags t
                JOIN Game_Tags gt ON t.tag_id = gt.tag_id
                WHERE t.tag_name IN ({placeholders})
                GROUP BY gt.game_id
                HAVING COUNT(*) = %s
            ) matched
            JOIN Games g ON matched.game_id = g.game_id
            WHERE g.price <= %s {paid_filter}
        """
        cursor.execute(count_sql, (*tag_list, len(tag_list), max_price))
        total_count = cursor.fetchone()["total_count"]
        total_pages = max(1, (total_count + page_size - 1) // page_size)

        sql = f"""
            SELECT 
                g.game_id,
                g.title,
                g.price,
                g.developer,
                DATE_FORMAT(g.release_date, '%Y-%m-%d') AS release_date,
                g.avg_rating,
                g.review_count,
                CASE WHEN ul.user_id IS NOT NULL THEN 1 ELSE 0 END AS is_owned
            FROM (
                SELECT gt.game_id
                FROM Tags t
                JOIN Game_Tags gt ON t.tag_id = gt.tag_id
                WHERE t.tag_name IN ({placeholders})
                GROUP BY gt.game_id
                HAVING COUNT(*) = %s
            ) matched
            JOIN Games g ON matched.game_id = g.game_id
            LEFT JOIN User_Library ul ON g.game_id = ul.game_id AND ul.user_id = %s
            WHERE g.price <= %s {paid_filter}
            ORDER BY {order_clause}
            LIMIT %s OFFSET %s
        """
        cursor.execute(
            sql, (*tag_list, len(tag_list), user_id, max_price, page_size, offset)
        )
        games = cursor.fetchall()

    else:
        count_sql = f"SELECT COUNT(*) AS total_count FROM Games g WHERE g.price <= %s {paid_filter}"
        cursor.execute(count_sql, (max_price,))
        total_count = cursor.fetchone()["total_count"]
        total_pages = max(1, (total_count + page_size - 1) // page_size)

        sql = f"""
            SELECT 
                g.game_id,
                g.title,
                g.price,
                g.developer,
                DATE_FORMAT(g.release_date, '%Y-%m-%d') AS release_date,
                g.avg_rating,
                g.review_count,
                CASE WHEN ul.user_id IS NOT NULL THEN 1 ELSE 0 END AS is_owned
            FROM Games g
            LEFT JOIN User_Library ul ON g.game_id = ul.game_id AND ul.user_id = %s
            WHERE g.price <= %s {paid_filter}
            ORDER BY {order_clause}
            LIMIT %s OFFSET %s
        """
        cursor.execute(sql, (user_id, max_price, page_size, offset))
        games = cursor.fetchall()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    cursor.close()
    conn.close()

    for g in games:
        g["avg_rating"] = float(g["avg_rating"])

    return jsonify({
        "query_time_ms": elapsed_ms,
        "page": page,
        "total_pages": total_pages,
        "total_count": total_count,
        "selected_tags": tag_list,
        "games": games,
    })


# 4. ✨ AI 自然語言轉 SQL 智慧檢索
@app.route("/api/ai_search", methods=["POST"])
def ai_search_games():
    data = request.json or {}
    prompt_text = str(data.get("prompt", "")).strip()
    user_id = int(data.get("user_id", 1))

    if not prompt_text:
        return (
            jsonify({"success": False, "message": "請輸入想尋找的遊戲描述！"}),
            400,
        )

    if (
        not GEMINI_API_KEY
        or GEMINI_API_KEY == "在這裡貼上你的Gemini_API_Key"
    ):
        return (
            jsonify({
                "success": False,
                "message": "尚未設定 Gemini API Key，請先在 app.py 第 18 行填入您的金鑰。",
            }),
            500,
        )

    system_instruction = """
你是一位精通 MySQL 的資料庫查詢專家，負責將使用者的自然語言需求轉譯為安全的 MySQL SELECT 查詢語法。

【資料庫 Schema】
1. Games (game_id INT PK, title VARCHAR, price INT, developer VARCHAR, release_date DATE, avg_rating DECIMAL(3,2), review_count INT)
   - price 單位為新台幣 (0 代表免費遊玩)。
2. Tags (tag_id INT PK, tag_name VARCHAR)
   - 資料庫內常見中文標籤包含：'動作', 'RPG', '休閒', '模擬', '策略', '冒險', '獨立', '射擊', '生存', '恐怖', '競速', '解謎', '開放世界', '多人連線', '單人'。
3. Game_Tags (game_id INT, tag_id INT) - 遊戲與標籤的多對多關聯表。
4. Reviews (review_id INT PK, user_id INT, game_id INT, rating INT, comment TEXT, created_at DATETIME)

【輸出規則（務必嚴格遵守）】
1. 只輸出純 SQL 語句，絕對不要包含 markdown 標記（如 ```sql）、解釋文字或註解。
2. 查詢結果的 SELECT 欄位必須嚴格固定為以下 7 個欄位別名（不要使用 SELECT DISTINCT，改用文末的 GROUP BY 去重）：
   SELECT g.game_id, g.title, g.price, g.developer, DATE_FORMAT(g.release_date, '%Y-%m-%d') AS release_date, g.avg_rating, g.review_count
3. 若條件涉及遊戲類型（例如恐怖、多人、動作），請透過 JOIN Game_Tags gt ON g.game_id = gt.game_id JOIN Tags t ON gt.tag_id = t.tag_id 過濾；查詢務必加上 GROUP BY g.game_id, g.title, g.price, g.developer, g.release_date, g.avg_rating, g.review_count（若需同時符合多個標籤，再加上 HAVING COUNT(DISTINCT t.tag_id) = 標籤數量）。若需依發售日排序，請使用 ORDER BY g.release_date DESC。
4. 務必在語句最後加上 LIMIT 25。
5. 嚴禁產生任何非 SELECT 的語法（如 DROP, DELETE, UPDATE, INSERT）。
"""

    try:
        t_ai = time.perf_counter()
        client = genai.Client(api_key=GEMINI_API_KEY)
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=f"{system_instruction}\n\n使用者需求：{prompt_text}",
        )
        ai_ms = round((time.perf_counter() - t_ai) * 1000, 2)

        raw_sql = (response.text or "").strip()
        clean_sql = re.sub(
            r"^```[a-zA-Z]*\s*|\s*```$", "", raw_sql, flags=re.MULTILINE
        ).strip()
        clean_sql = clean_sql.rstrip(";").strip()

        if not clean_sql.upper().startswith("SELECT"):
            return (
                jsonify({
                    "success": False,
                    "generated_sql": clean_sql,
                    "message": "🛡️ 資安防火牆攔截：系統僅允許執行 SELECT 唯讀檢索，已拒絕非查詢指令！",
                }),
                403,
            )

        if ";" in clean_sql or re.search(
            r"\b(DROP|DELETE|UPDATE|INSERT|ALTER|TRUNCATE|GRANT|REVOKE|CREATE|REPLACE|EXEC|INTO)\b",
            clean_sql,
            re.IGNORECASE,
        ):
            return (
                jsonify({
                    "success": False,
                    "generated_sql": clean_sql,
                    "message": "🛡️ SQL Injection 防護攔截：偵測到危險關鍵字，已自動阻斷執行！",
                }),
                403,
            )

        if re.search(r"\bGROUP BY\b", clean_sql, re.IGNORECASE):
            clean_sql = re.sub(
                r"\bSELECT\s+DISTINCT\b",
                "SELECT",
                clean_sql,
                count=1,
                flags=re.IGNORECASE,
            )
        clean_sql = re.sub(
            r"\bORDER BY\s+g\.release_date\b",
            "ORDER BY release_date",
            clean_sql,
            flags=re.IGNORECASE,
        )

        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        t_sql = time.perf_counter()
        cursor.execute(clean_sql)
        games = cursor.fetchall()
        sql_ms = round((time.perf_counter() - t_sql) * 1000, 2)

        cursor.execute(
            "SELECT game_id FROM User_Library WHERE user_id = %s", (user_id,)
        )
        owned_ids = {row["game_id"] for row in cursor.fetchall()}

        cursor.close()
        conn.close()

        for g in games:
            g["avg_rating"] = float(g.get("avg_rating") or 0.0)
            g["is_owned"] = 1 if g["game_id"] in owned_ids else 0

        return jsonify({
            "success": True,
            "generated_sql": clean_sql,
            "ai_time_ms": ai_ms,
            "sql_time_ms": sql_ms,
            "count": len(games),
            "games": games,
        })

    except Exception as e:
        return (
            jsonify({
                "success": False,
                "message": f"AI 檢索執行失敗：{str(e)}",
            }),
            500,
        )


# 5. 單一遊戲詳細資訊、所有標籤與評論列表（含該玩家是否已評論過）
@app.route("/api/games/<int:game_id>", methods=["GET"])
def get_game_detail(game_id):
    user_id = int(request.args.get("user_id", 1))
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute(
        """
        SELECT 
            g.game_id,
            g.title,
            g.price,
            g.developer,
            DATE_FORMAT(g.release_date, '%Y-%m-%d') AS release_date,
            g.avg_rating,
            g.review_count,
            CASE WHEN ul.user_id IS NOT NULL THEN 1 ELSE 0 END AS is_owned,
            CASE WHEN ur.review_id IS NOT NULL THEN 1 ELSE 0 END AS has_reviewed
        FROM Games g
        LEFT JOIN User_Library ul ON g.game_id = ul.game_id AND ul.user_id = %s
        LEFT JOIN Reviews ur ON g.game_id = ur.game_id AND ur.user_id = %s
        WHERE g.game_id = %s
    """,
        (user_id, user_id, game_id),
    )
    game = cursor.fetchone()

    if not game:
        cursor.close()
        conn.close()
        return jsonify({"message": "找不到該遊戲"}), 404

    game["avg_rating"] = float(game["avg_rating"])

    cursor.execute(
        """
        SELECT t.tag_name
        FROM Tags t
        JOIN Game_Tags gt ON t.tag_id = gt.tag_id
        WHERE gt.game_id = %s
    """,
        (game_id,),
    )
    tags = [row["tag_name"] for row in cursor.fetchall()]

    cursor.execute(
        """
        SELECT 
            r.review_id,
            u.username,
            r.rating,
            r.comment,
            DATE_FORMAT(r.created_at, '%Y-%m-%d %H:%i') AS created_at
        FROM Reviews r
        JOIN Users u ON r.user_id = u.user_id
        WHERE r.game_id = %s
        ORDER BY r.created_at DESC, r.review_id DESC
        LIMIT 30
    """,
        (game_id,),
    )
    reviews = cursor.fetchall()

    cursor.close()
    conn.close()

    return jsonify({"game": game, "tags": tags, "reviews": reviews})


# 6. ACID 交易購買 API
@app.route("/api/buy", methods=["POST"])
def buy_game():
    data = request.json
    user_id = int(data.get("user_id", 1))
    game_id = int(data.get("game_id"))

    conn = get_db()
    conn.autocommit = False
    cursor = conn.cursor(dictionary=True)

    try:
        conn.start_transaction()
        cursor.execute(
            "SELECT title, price FROM Games WHERE game_id = %s", (game_id,)
        )
        game = cursor.fetchone()
        if not game:
            conn.rollback()
            return jsonify({"success": False, "message": "找不到此遊戲"}), 404

        cursor.execute(
            "INSERT INTO User_Library (user_id, game_id) VALUES (%s, %s)",
            (user_id, game_id),
        )
        conn.commit()
        return jsonify({
            "success": True,
            "message": f"購買成功！「{game['title']}」已寫入個人遊戲庫 (COMMIT 完成)",
        })

    except mysql.connector.IntegrityError:
        conn.rollback()
        return (
            jsonify({
                "success": False,
                "message": "⚠️ ACID 交易攔截 (ROLLBACK)：您已擁有此遊戲，複合主鍵 (user_id, game_id) 已自動擋下重複購買！",
            }),
            409,
        )

    except Exception as e:
        conn.rollback()
        return (
            jsonify({"success": False, "message": f"交易異常已回滾：{str(e)}"}),
            500,
        )

    finally:
        cursor.close()
        conn.close()


# 7. 查詢個人遊戲庫（含是否已評論狀態）
@app.route("/api/library/<int:user_id>", methods=["GET"])
def get_library(user_id):
    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        """
        SELECT 
            g.game_id,
            g.title,
            g.price,
            g.developer,
            DATE_FORMAT(ul.purchase_date, '%Y-%m-%d %H:%i') AS purchase_date,
            g.avg_rating,
            g.review_count,
            CASE WHEN r.review_id IS NOT NULL THEN 1 ELSE 0 END AS has_reviewed
        FROM User_Library ul
        JOIN Games g ON ul.game_id = g.game_id
        LEFT JOIN Reviews r ON ul.game_id = r.game_id AND r.user_id = ul.user_id
        WHERE ul.user_id = %s
        ORDER BY ul.purchase_date DESC
    """,
        (user_id,),
    )
    items = cursor.fetchall()
    cursor.close()
    conn.close()

    for item in items:
        item["avg_rating"] = float(item["avg_rating"])
    return jsonify({"library": items})


# 8. 新增玩家評論（強制一人一遊戲限評一次）
@app.route("/api/review", methods=["POST"])
def add_review():
    data = request.json
    user_id = int(data.get("user_id", 1))
    game_id = int(data.get("game_id"))
    rating = int(data.get("rating", 5))
    comment = str(data.get("comment", "")).strip() or "推薦這款遊戲！"

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    # 檢查 1：是否已購買遊戲入庫
    cursor.execute(
        "SELECT 1 FROM User_Library WHERE user_id = %s AND game_id = %s",
        (user_id, game_id),
    )
    if not cursor.fetchone():
        cursor.close()
        conn.close()
        return (
            jsonify(
                {"success": False, "message": "請先購買遊戲入庫後再進行評論！"}
            ),
            403,
        )

    # 檢查 2：是否已經評論過此遊戲
    cursor.execute(
        "SELECT 1 FROM Reviews WHERE user_id = %s AND game_id = %s",
        (user_id, game_id),
    )
    if cursor.fetchone():
        cursor.close()
        conn.close()
        return (
            jsonify({
                "success": False,
                "message": "⚠️ 資料庫限制攔截：您已經評論過這款遊戲，每位玩家對同一款遊戲僅能評論一次！",
            }),
            409,
        )

    try:
        cursor.execute(
            "INSERT INTO Reviews (user_id, game_id, rating, comment) VALUES (%s, %s, %s, %s)",
            (user_id, game_id, rating, comment),
        )
        conn.commit()
    except mysql.connector.IntegrityError:
        conn.rollback()
        cursor.close()
        conn.close()
        return (
            jsonify({
                "success": False,
                "message": "⚠️ 複合唯一鍵攔截：每位玩家對同一款遊戲僅能評論一次！",
            }),
            409,
        )

    cursor.execute(
        "SELECT avg_rating, review_count FROM Games WHERE game_id = %s",
        (game_id,),
    )
    stats = cursor.fetchone()
    new_avg = float(stats["avg_rating"]) if stats else 0.0
    new_count = stats["review_count"] if stats else 0

    cursor.close()
    conn.close()
    return jsonify({
        "success": True,
        "new_avg_rating": new_avg,
        "new_review_count": new_count,
        "message": f"已送出 {rating} 星評論！\n最新平均星等：★ {new_avg:.2f}（共 {new_count} 則評價）",
    })


if __name__ == "__main__":
    bootstrap_database()
    app.run(host="0.0.0.0", port=5000, debug=True)