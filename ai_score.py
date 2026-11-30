"""
ai_score.py - Performance Score (0-100) por partida, ajustado al rol.

Funcion pura y determinista: sin I/O, sin aleatoriedad, sin reloj, sin dependencias externas
(se puede importar desde cualquier capa: tracker, PyWebView, tests).

    compute_ai_score(participant_stats, match_duration_sec, role) -> {"score", "grade", "breakdown"}

`participant_stats` usa el esquema del registro del Tracker (kills, deaths, assists, cs, damage,
vision_score, team_kills) y tambien acepta los nombres crudos de match-v5. `team_kills` es opcional:
si falta (p. ej. historial local del cliente), la participacion en kills se omite y el resto de pesos
se renormaliza.
"""

from typing import Optional

# Metrica -> (suelo, medio, elite): suelo=0 puntos, medio=50, elite=100 (interpolacion lineal por tramos).
_ANCHORS = {
    "TOP":     {"kda": (0.8, 2.6, 6.0), "cs": (3.5, 6.5, 8.5), "kp": (0.30, 0.50, 0.70),
                "dmg": (280, 600, 950),  "vis": (0.35, 0.80, 1.50)},
    "JUNGLE":  {"kda": (1.0, 3.0, 6.5), "cs": (2.5, 5.0, 6.8), "kp": (0.40, 0.60, 0.78),
                "dmg": (180, 430, 750),  "vis": (0.50, 1.10, 1.90)},
    "MID":     {"kda": (0.8, 2.6, 6.0), "cs": (3.5, 6.8, 9.0), "kp": (0.35, 0.55, 0.72),
                "dmg": (330, 700, 1100), "vis": (0.40, 0.90, 1.60)},
    "ADC":     {"kda": (0.8, 2.8, 6.0), "cs": (3.8, 7.2, 9.5), "kp": (0.35, 0.58, 0.75),
                "dmg": (380, 780, 1200), "vis": (0.30, 0.70, 1.30)},
    "SUPPORT": {"kda": (1.0, 3.2, 7.0), "cs": (0.2, 1.0, 2.0), "kp": (0.40, 0.62, 0.80),
                "dmg": (80, 230, 450),   "vis": (1.00, 2.20, 3.50)},
}
_ANCHORS["DEFAULT"] = _ANCHORS["MID"]       # rol desconocido / ARAM

# Pesos por rol (suman 1.0). El CS no puntua al SUPPORT; la vision pesa mucho mas en SUPPORT.
_WEIGHTS = {
    "TOP":     {"kda": 0.25, "cs": 0.25, "kp": 0.10, "dmg": 0.30, "vis": 0.10},
    "JUNGLE":  {"kda": 0.25, "cs": 0.15, "kp": 0.30, "dmg": 0.20, "vis": 0.10},
    "MID":     {"kda": 0.25, "cs": 0.25, "kp": 0.15, "dmg": 0.30, "vis": 0.05},
    "ADC":     {"kda": 0.25, "cs": 0.25, "kp": 0.10, "dmg": 0.35, "vis": 0.05},
    "SUPPORT": {"kda": 0.30, "cs": 0.00, "kp": 0.30, "dmg": 0.05, "vis": 0.35},
    "DEFAULT": {"kda": 0.30, "cs": 0.10, "kp": 0.25, "dmg": 0.30, "vis": 0.05},
}

# (puntuacion minima, grado), de mayor a menor
GRADES = ((90, "S+"), (80, "S"), (68, "A"), (55, "B"), (42, "C"), (0, "D"))

_ROLE_ALIASES = {
    "TOP": "TOP", "JUNGLE": "JUNGLE", "JG": "JUNGLE", "JNG": "JUNGLE",
    "MID": "MID", "MIDDLE": "MID",
    "ADC": "ADC", "BOT": "ADC", "BOTTOM": "ADC",
    "SUPPORT": "SUPPORT", "SUP": "SUPPORT", "UTILITY": "SUPPORT",
}

MIN_DURATION_SEC = 60        # evita divisiones por ~0 y ratios absurdos en partidas casi vacias


def _num(stats: dict, *keys, default: float = 0.0) -> float:
    """Primer valor numerico finito y no negativo entre `keys`; si no hay ninguno, `default`."""
    for k in keys:
        v = stats.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if v != v or v in (float("inf"), float("-inf")):      # NaN / inf
            continue
        return float(v) if v > 0 else 0.0
    return default


def _scale(value: float, anchors: tuple) -> float:
    """Interpolacion lineal por tramos: suelo -> 0, medio -> 50, elite -> 100 (recortado)."""
    lo, mid, hi = anchors
    if value <= lo:
        return 0.0
    if value <= mid:
        return 50.0 * (value - lo) / (mid - lo)
    if value >= hi:
        return 100.0
    return 50.0 + 50.0 * (value - mid) / (hi - mid)


def normalize_role(role) -> str:
    """'MIDDLE'/'bottom'/'UTILITY'... -> TOP/JUNGLE/MID/ADC/SUPPORT; cualquier otra cosa -> 'DEFAULT'."""
    return _ROLE_ALIASES.get(str(role or "").strip().upper(), "DEFAULT")


def grade_for(score: float) -> str:
    for floor, grade in GRADES:
        if score >= floor:
            return grade
    return "D"


def compute_ai_score(participant_stats: dict, match_duration_sec: float, role: Optional[str]) -> dict:
    """Puntuacion de rendimiento 0-100 + grado (S+, S, A, B, C, D).

    Pondera KDA, CS/min, KP%, dano a campeones/min y vision/min con anclas y pesos del rol jugado.
    Devuelve {"score": int, "grade": str, "breakdown": {metrica: puntos 0-100 | ausentes si no aplican}}.
    """
    stats = participant_stats if isinstance(participant_stats, dict) else {}
    r = normalize_role(role)
    minutes = max(_num({"d": match_duration_sec}, "d"), float(MIN_DURATION_SEC)) / 60.0

    kills = _num(stats, "kills")
    deaths = _num(stats, "deaths")
    assists = _num(stats, "assists")
    cs = _num(stats, "cs") or (_num(stats, "totalMinionsKilled") + _num(stats, "neutralMinionsKilled"))
    damage = _num(stats, "damage", "totalDamageDealtToChampions")
    vision = _num(stats, "vision_score", "visionScore")
    team_kills = _num(stats, "team_kills")

    values = {
        "kda": (kills + assists) / max(1.0, deaths),
        "cs": cs / minutes,
        "dmg": damage / minutes,
        "vis": vision / minutes,
    }
    if team_kills > 0:                                   # sin kills de equipo no hay KP% fiable
        values["kp"] = min(1.0, (kills + assists) / team_kills)

    weights = _WEIGHTS[r]
    anchors = _ANCHORS[r]
    parts = {m: _scale(v, anchors[m]) for m, v in values.items()}
    total_w = sum(weights[m] for m in parts)
    if total_w <= 0:
        raw = 0.0
    else:
        raw = sum(weights[m] * parts[m] for m in parts) / total_w
    score = int(round(max(0.0, min(100.0, raw))))
    return {"score": score, "grade": grade_for(score),
            "breakdown": {m: int(round(p)) for m, p in parts.items()}}
