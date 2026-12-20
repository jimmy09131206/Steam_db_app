import random
import mysql.connector
import pandas as pd

# 1. MySQL 連線設定
DB_CONFIG = {
    "host": "127.0.0.1",
    "user": "root",
    "password": "你的資料庫密碼",  # 若有設定密碼請填入
    "database": "steam_db",
}

# 將常見英文標籤對應成中文，完美相容簡報中的「動作」、「模擬」等查詢，同時保留其餘真實英文標籤
TAG_TRANSLATION = {
    "Action": "動作",
    "RPG": "RPG",
    "Casual": "休閒",
    "Simulation": "模擬",
    "Strategy": "策略",
    "Adventure": "冒險",
    "Indie": "獨立",
    "Shooter": "射擊",
    "Survival": "生存",
    "Horror": "恐怖",
    "Racing": "競速",
    "Puzzle": "解謎",
    "Open World": "開放世界",
    "Multiplayer": "多人連線",
    "Singleplayer": "單人",
}


def import_data():
    print("讀取 games.csv 中...")
    # 讀取前 100,000 筆有效遊戲（若想全匯入可拿掉 nrows=100000）
    df = pd.read_csv("games.csv", nrows=100000)
    df = df.dropna(subset=["AppID", "Name", "Tags"]).copy()

    conn = mysql.connector.connect(**DB_CONFIG)
    cursor = conn.cursor()

    # 清空舊測試資料（依外鍵順序刪除）
    cursor.execute("SET FOREIGN_KEY_CHECKS = 0;")
    for table in [
        "Reviews",
        "User_Library",
        "Game_Tags",
        "Games",
        "Tags",
        "Users",
    ]:
        cursor.execute(f"TRUNCATE TABLE {table};")
    cursor.execute("SET FOREIGN_KEY_CHECKS = 1;")
    conn.commit()

    # 2. 建立 100 名模擬玩家帳號（供評論與購買使用）
    users_data = [
        (f"SteamPlayer_{i}", f"player{i}@example.com") for i in range(1, 101)
    ]
    users_data[0] = ("DemoPlayer_A", "player_a@fju.edu.tw")
    users_data[1] = ("DemoPlayer_B", "player_b@fju.edu.tw")
    cursor.executemany(
        "INSERT INTO Users (username, email) VALUES (%s, %s)", users_data
    )
    conn.commit()
    print(f"✅ 寫入 Users: {len(users_data)} 筆")

    # 3. 整理 Games 與 Tags
    games_records = []
    tag_set = set()
    raw_game_tags = []  # (game_id, tag_name)
    game_sentiment = []  # (game_id, positive_ratio)

    for _, row in df.iterrows():
        game_id = int(row["AppID"])
        title = str(row["Name"])[:145]
        # 美金售價換算為台幣整數（免費遊戲為 0）
        price_usd = float(row["Price"]) if pd.notnull(row["Price"]) else 0.0
        price_twd = int(round(price_usd * 32))

        dev = (
            str(row["Developers"]).split(",")[0][:95]
            if pd.notnull(row["Developers"])
            else "Unknown Studio"
        )
        parsed_date = pd.to_datetime(row["Release date"], errors="coerce")
        rel_date = (
            parsed_date.strftime("%Y-%m-%d")
            if pd.notnull(parsed_date)
            else "2020-01-01"
        )

        games_records.append((game_id, title, price_twd, dev, rel_date))

        # 解析真實 Tags（最多取前 6 個核心標籤，兼顧資料量與查詢精準度）
        tags_list = [
            t.strip() for t in str(row["Tags"]).split(",") if t.strip()
        ][:6]
        for t in tags_list:
            mapped_tag = TAG_TRANSLATION.get(t, t)[:45]
            tag_set.add(mapped_tag)
            raw_game_tags.append((game_id, mapped_tag))

        # 記錄真實好評率，供後續生成真實感評論
        pos = int(row["Positive"]) if pd.notnull(row["Positive"]) else 0
        neg = int(row["Negative"]) if pd.notnull(row["Negative"]) else 0
        if pos + neg > 0:
            game_sentiment.append((game_id, pos / (pos + neg)))

    # 批次寫入 Games
    batch_size = 10000
    for i in range(0, len(games_records), batch_size):
        cursor.executemany(
            "INSERT IGNORE INTO Games (game_id, title, price, developer, release_date) VALUES (%s, %s, %s, %s, %s)",
            games_records[i : i + batch_size],
        )
        conn.commit()
    print(f"✅ 寫入 Games: {len(games_records)} 筆")

    # 批次寫入 Tags 並取得 tag_id 對照表
    tag_list = sorted(list(tag_set))
    cursor.executemany(
        "INSERT IGNORE INTO Tags (tag_name) VALUES (%s)",
        [(t,) for t in tag_list],
    )
    conn.commit()

    cursor.execute("SELECT tag_id, tag_name FROM Tags")
    tag_map = {name: tid for tid, name in cursor.fetchall()}
    print(f"✅ 寫入 Tags: {len(tag_map)} 筆")

    # 4. 批次寫入 Game_Tags（約 40~50 萬筆）
    game_tags_records = list(
        set((gid, tag_map[tname]) for gid, tname in raw_game_tags)
    )
    for i in range(0, len(game_tags_records), batch_size):
        cursor.executemany(
            "INSERT IGNORE INTO Game_Tags (game_id, tag_id) VALUES (%s, %s)",
            game_tags_records[i : i + batch_size],
        )
        conn.commit()
    print(f"✅ 寫入 Game_Tags: {len(game_tags_records)} 筆")

    # 5. 依據真實好評率生成 160,000 筆 Reviews
    good_comments = [
        "神作無誤，強烈推薦！",
        "玩了上百小時還是很好玩",
        "特價入手超划算",
        "畫面與音樂都很棒",
        "Highly recommended!",
    ]
    bad_comments = [
        "優化有點差，會掉幀",
        "玩法重複性太高",
        "不值這個原價，等特價再說",
    ]
    reviews_records = []
    for _ in range(160000):
        gid, pos_ratio = random.choice(game_sentiment)
        uid = random.randint(1, 100)
        if random.random() < pos_ratio:
            rating = random.choice([4, 5, 5])
            comment = random.choice(good_comments)
        else:
            rating = random.choice([1, 2, 3])
            comment = random.choice(bad_comments)
        reviews_records.append((uid, gid, rating, comment))

    for i in range(0, len(reviews_records), batch_size):
        cursor.executemany(
            "INSERT INTO Reviews (user_id, game_id, rating, comment) VALUES (%s, %s, %s, %s)",
            reviews_records[i : i + batch_size],
        )
        conn.commit()
    print(f"✅ 寫入 Reviews: {len(reviews_records)} 筆")

    total = (
        len(users_data)
        + len(games_records)
        + len(tag_map)
        + len(game_tags_records)
        + len(reviews_records)
    )
    print(f"\n🎉 全部匯入完成！資料庫總筆數：{total:,} 筆")

    cursor.close()
    conn.close()


if __name__ == "__main__":
    import_data()