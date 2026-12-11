"""Mode suggestions for the destination game. Players can always enter another mode."""
TFT = "聯盟戰棋 TFT"
DOUBLE_UP = "雙人搭檔（Double Up）"
GAME_LABELS = {"tft": TFT, "fc": "EA SPORTS FC", "2k": "NBA 2K", "2k27": "NBA 2K27"}
MODE_PRESETS = {
    "tft": (DOUBLE_UP, "積分對戰", "一般對戰／練習陣容"),
    "fc": ("Clubs 球會", "Clubs Rush", "UT Rush", "合作賽季", "友誼賽"),
    "2k": ("REC", "Park", "The Theatre", "MyTEAM 合作"),
    "2k27": ("REC", "Park", "The Theatre", "Crew HQ", "MyTEAM 合作", "Street Kings 打電腦"),
}

PLAN_MODES = {
    **{label: MODE_PRESETS[key] for key, label in GAME_LABELS.items()},
    "Monster Hunter": ("任務求援", "收集素材", "新手同行"),
    "GTA": ("搶劫任務", "差事", "自由模式"),
    "Helldivers 2": ("推進任務", "收集樣本", "新手同行"),
    "Battlefield 6": ("征服", "突破"),
    "Delta Force": ("烽火地帶", "全面戰場"),
    "Apex Legends": ("積分聯賽", "一般對戰"),
    "The First Descendant": ("任務推進", "收集素材"),
    "Where Winds Meet": ("多人挑戰", "探索"),
}
