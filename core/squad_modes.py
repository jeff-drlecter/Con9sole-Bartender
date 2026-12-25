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


def category_game(channel):
    """Shared destination-category recognition for plans and voice recruitment."""
    from features.central_layout import layout_for
    layout = layout_for(getattr(channel, 'guild', None))
    if layout and layout.reserved(channel):
        from features.squad_game_chat import GAME_CHATS, central_chat
        game = central_chat(channel)
        if not game and channel.category_id == layout.active_category_id:
            from features.central_voice import room_game
            game = room_game(channel)
        return GAME_CHATS[game.chat_id][2] if game and game.chat_id in GAME_CHATS else ""
    return game_from_title(str(getattr(getattr(channel, "category", None), "name", "")))


def game_from_title(title):
    name = title.casefold()
    for fragment, label in (
        ("TFT", TFT), ("聯盟戰棋", TFT), ("GTA", "GTA"),
        ("NBA 2K27", "NBA 2K27"), ("NBA 2K", "NBA 2K"),
        ("EA SPORTS FC", "EA SPORTS FC"), ("Helldivers", "Helldivers 2"),
        ("魔物獵人", "Monster Hunter"), ("Monster Hunter", "Monster Hunter"),
        ("Battlefield", "Battlefield 6"), ("Delta Force", "Delta Force"),
        ("Apex", "Apex Legends"), ("First Descendant", "The First Descendant"),
        ("燕雲十六聲", "Where Winds Meet"), ("Where Winds Meet", "Where Winds Meet"),
        ("2K", "NBA 2K"), ("FC", "EA SPORTS FC"),
    ):
        if fragment.casefold() in name:
            return label
    return ""


def voice_profile(channel, session):
    game = category_game(channel)
    stored = session.get("profile")
    # Keep a previously chosen NBA edition within the same game family.
    if game in ("NBA 2K", "NBA 2K27") and stored in ("2k", "2k27"):
        return stored
    if game:
        return next((key for key, label in GAME_LABELS.items() if label == game), game)
    return stored if stored in GAME_LABELS else ""


def recruitment_context(channel, session):
    """Detect a category or manual game change while an ephemeral form is open."""
    return category_game(channel), session.get("profile"), session.get("game")


def category_voice_game(channel, session):
    """Game to save after an explicit edit in a recognized category."""
    game = category_game(channel)
    if game in ("NBA 2K", "NBA 2K27"):
        if session.get("game") in ("NBA 2K", "NBA 2K27"):
            return session["game"]
        return GAME_LABELS[voice_profile(channel, session)]
    return game


def voice_topic_game(channel, session):
    """Retain the historical voice-subscription labels, including decorated categories."""
    profile = session.get("profile")
    from features.central_layout import layout_for
    layout = layout_for(getattr(channel, 'guild', None))
    if layout and layout.reserved(channel):
        from features.central_voice import room_game
        game = room_game(channel)
        if not game:
            return ""
        name = game.legacy_title or game.label
    else:
        name = str(getattr(getattr(channel, "category", None), "name", ""))
    if profile not in GAME_LABELS and profile != "other":
        lowered = name.casefold()
        profile = ("tft" if "tft" in lowered or "聯盟戰棋" in lowered else
                   "2k" if "2k" in lowered else "fc" if "fc" in lowered else "")
    return session.get("game") or GAME_LABELS.get(profile, "") or name
