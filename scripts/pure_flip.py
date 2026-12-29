#!/usr/bin/env python3
"""Pure-flip focus for the WoW: Forever AH dashboard (pure Python 3.12 stdlib).

Owner rule (2026-12-28): the headline picks -- hero "Highest-conviction play", Gemini top_actions, flip_candidates,
overnight picks (deterministic overnight_candidates and Gemini overnight_buy_before_bed) -- are PURE buy-low /
sell-high flips with good profit backed by observed data. Two deterministic layers enforce it even when Gemini
ignores the prompt (its output is untrusted), and both run on every build / analyze step (idempotent):

1. Cooldown crafts are not flips. Mooncloth (95h), every Transmute (Arcanite / Legionite share 47h, element and
   metal transmutes) and other periodic cooldown crafts (Refined Deeprock Salt, TBC cloth CDs) are removed from the
   pick lists: a play whose category is "cooldown", whose title / item / buy / hold text names a transmute or a
   cooldown ("CD", "95h"), or that buys a cooldown's reagents to make its product. Buying a cooldown OUTPUT (e.g.
   Arcanite Bar) cheap and relisting it higher is a normal flip and stays. Top actions must be flips
   (category flip / timing / overnight): craft, shuffle and farm plays are removed as "not a flip". Cooldown
   margins (cooldown_margins) and the scorecard history are untouched; they are shown in ONE compact
   "Cooldown crafts" side note. Free text (verdict, capital plan, tiers, playbook, watchouts) loses the clauses
   that push cooldowns; a cooldown allocation bucket is dropped.

2. Data gate (thresholds chosen for the history actually stored: ~7 daily rollups and ~14 per-run scans per item,
   quant_engine record fields; nothing is estimated). A headline flip needs ALL of:
     history  >= PF_MIN_DAYS (5) observed days AND >= PF_MIN_OBS (8) observations in 14 days (our scans + daily
              rollups); typical liquid items have 7 days / 16-20 observations, so this only rejects items seen a few
              times (quant med7 itself needs 4 daily values, the trend 5)
     volume   sold/day known (Forever AH, the screener's or the quant liquidity record) and >= PF_MIN_SPD (20, the
              Trap Shield "illiquid" warning line; the overnight screener already asks 50)
     price    a verifiable buy and sell price (free text Gemini prices that do not parse are dropped)
     target   sell target <= the observed median of daily prices (7d median, else 14d; each needs >= 4 / 7 daily
              values) + 0.5% for the 0.01g display rounding: never a single outlier listing
     roi      net after the 5% AH cut (minus the expected deposit loss when Trap Shield knows it) >= PF_MIN_ROI_PCT
              (10%, = quant_engine.TARGET_NET_ROI) of the buy price
     net      net x the bankroll-safe quantity >= PF_MIN_NET_G (1.00g): 7 copper on one ring is not a pick
   Picks that miss are dropped (fewer picks rather than weak ones) and counted by reason: overnight_candidates
   ["data_gated"] / stats["data_gate"] for the screener and analysis["pure_flip"] for the brief. Each surviving
   pick carries "ev" = {n: observations, d: days, spd: sold/day, med: median copper the target is backed by,
   mw: 7|14 day window, mn: its daily values} rendered as a compact evidence line.

After the gate the overnight allocation is re-fitted (trap_filters.allocate_overnight). If no Gemini flip survives,
deterministic flips that pass the same gate (fitted overnight candidates, then trap-checked quant flips you can buy
now) fill top_actions; with none, a single "hold gold" action (category timing, no item, never scored) remains.
The hero line is rewritten to the #1 surviving pick when it names a cooldown or a removed play.
"""

from __future__ import annotations

import re

import trap_filters as tf

AH_KEEP = 0.95
PF_MIN_DAYS = 5
PF_MIN_OBS = 8
PF_MIN_SPD = 20.0
PF_MIN_ROI_PCT = 10.0
PF_MIN_NET_G = 1.0
PF_TARGET_TOL = 1.005
GATE_ORDER = ("history", "volume", "price", "target", "roi", "net")
DROP_LABEL = {
    "cooldown": "cooldown craft",
    "not_flip": "craft, not a flip",
    "history": f"history <{PF_MIN_DAYS}d/{PF_MIN_OBS} obs",
    "volume": f"sold/day unknown or <{PF_MIN_SPD:g}",
    "price": "price unverifiable",
    "target": "target above observed median",
    "roi": f"ROI <{PF_MIN_ROI_PCT:g}%",
    "net": f"net <{PF_MIN_NET_G:g}g",
}
FLIP_CATEGORIES = frozenset({"flip", "timing", "overnight"})
MAX_ACTIONS = 5

# Cooldown recipes by exact (normalized) name, besides every "Transmute: ..." and the cooldown_margins products
CD_RECIPES = frozenset({"mooncloth", "refined deeprock salt", "primal mooncloth", "shadowcloth", "spellcloth"})
CD_RE = re.compile(r"\btransmut\w*|\bcool\s?-?downs?\b|\bcds?\b|\b(?:95|47)\s?-?h(?:ours?|rs?)?\b", re.I)
# free text: a cooldown product named together with crafting words in the same clause
CD_CRAFT_RE = re.compile(r"\b(?:mooncloth|arcanite|legionite)\b(?![ -](?:gloves|boots|bag|robe|vest|shoulders|circlet|"
                         r"leggings|reagent))[^.;,]*?\b(?:uptime|cycles?|craft\w*)\b", re.I)
# free text: a cooldown's reagents bought for it ("Mooncloth reagents", "Arcanite mats", "for the Mooncloth CD")
CD_REAGENT_RE = re.compile(r"\b(?:mooncloth|arcanite|legionite)(?:\s+bars?)?\s+(?:reagents?|mats?|materials?|inputs?)\b|"
                           r"(?<!watch )(?<!wait )(?<!look )\bfor\s+(?:the\s+|your\s+)?(?:mooncloth|arcanite|legionite|transmut\w*)\b"
                           r"(?!\s+(?:bars?\s+)?(?:dips?|prices?|listings?|sales?|flips?|buyers?|gloves|boots|bag|robe|vest|"
                           r"shoulders|circlet|leggings)\b)", re.I)
# free text: cooldown crafts weighed against each other or by their craft margin ("Arcanite wins on net margin (8.08g vs
# 7.45g)", "Mooncloth beats Arcanite", "Mooncloth margin 32g") -- a flip warning ("Arcanite Bar (97%) and Mooncloth
# (88%) are buyout walls", "Arcanite Bar 6.1g vs 7g median", "Arcanite Bar flip margin") is not
_CD_PROD_RE = re.compile(r"\b(mooncloth|arcanite|legionite)\b(?![ -](?:gloves|boots|bag|robe|vest|shoulders|circlet|leggings))", re.I)
_CD_WIN_RE = re.compile(r"\b(?:margins?|wins?|beats?|outearns?|outperforms?|more profitable|per (?:cycle|craft|proc))\b", re.I)
_CD_VS_RE = re.compile(r"\b(?:vs\.?|versus|over|better|edge)(?!\w)", re.I)
_FLIP_WORD_RE = re.compile(r"\b(?:flip\w*|relist\w*|resell\w*|undercut\w*)\b", re.I)
# tiers / scale-up rule stay about flips: a clause adding crafts or farming goes ("add Flask of ... crafts")
NOT_FLIP_RE = re.compile(r"\b(?:craft(?:s|ing)?|farm(?:s|ing)?)\b", re.I)
_CLAUSE_RE = re.compile(r"((?<=[.;!?])\s+|,\s*(?:and then\s+|then\s+|but\s+)?)")
_DEPENDENT_RE = re.compile(r"\s*(?:not|never|nor|only|just|so|to|which|as|per|for|with|plus|e\.g\.|i\.e\.|\()(?:\b|\s)", re.I)
_PLUS_RE = re.compile(r"\s\+\s")
_LIST_RE = re.compile(r"\s*(?:,|;|\s\+\s|/|\band\b)\s*", re.I)
# a quantity needs a unit marker ("12u", "20 units", "3x"); a gold amount ("6.58g", "1.5x") never counts
_QTY_RE = re.compile(r"(?<![\d.,])(\d[\d,]*)\s*(?:u\b|units?\b|x\b|×)", re.I)
# batch_size only: a leading bare count ("20", "20 per run") that is not a gold amount ("6.58g total", "2g")
_INT_RE = re.compile(r"^\s*(\d[\d,]*)(?![\d.,])(?!\s*(?:g|s|c|gold|silver|copper)\b)\b", re.I)
_norm = tf._norm
_num = tf._num


# --------------------------------------------------------------------------- cooldown detection


def cooldown_info(latest: dict) -> dict:
    """{norm(product): {norm(reagent), ...}} for every tracked cooldown margin (Mooncloth, Arcanite Bar, ...)."""
    out: dict[str, set] = {}
    for cd in ((latest or {}).get("cooldown_margins") or {}).values():
        if isinstance(cd, dict) and cd.get("product"):
            out[_norm(cd["product"])] = {_norm(r.get("name")) for r in cd.get("reagents") or [] if isinstance(r, dict) and r.get("name")}
    return out


def is_cooldown_recipe(recipe_name, output_name=None, info: dict | None = None) -> bool:
    """A crafting row that is a periodic cooldown craft (Transmute: *, Mooncloth, a tracked cooldown's recipe)."""
    n = _norm(recipe_name)
    if n.startswith("transmute") or n in CD_RECIPES:
        return True
    return bool(info) and n in info and _norm(output_name or recipe_name) == n


def is_cooldown_play(x: dict, info: dict | None = None) -> bool:
    """A pitched play (top action / flip candidate / overnight pick) that is really a cooldown craft."""
    if not isinstance(x, dict):
        return False
    if str(x.get("category") or "").lower() == "cooldown":
        return True
    texts = [str(x.get(k) or "") for k in ("title", "item_name", "item", "max_buy", "buy_target", "buy_below", "hold_time", "batch_size")]
    if any(CD_RE.search(t) for t in texts):
        return True
    item = _norm(x.get("item_name") or x.get("item"))
    buy = _norm(" ".join(str(x.get(k) or "") for k in ("max_buy", "buy_target", "buy_below")))
    reagents = set((info or {}).get(item) or ()) | ({"felcloth"} if item == "mooncloth" else set())
    # buying the cooldown's reagents to make its product = the craft itself (buying the product is a flip)
    return any(r and re.search(r"\b" + re.escape(r) + r"\b", buy) for r in reagents)


def compares_cooldowns(text) -> bool:
    """A clause that weighs cooldown crafts by margin or against each other (checked per clause, so a flip warning
    next to it in the same block does not count)."""
    for piece in _CLAUSE_RE.split(str(text or ""))[::2]:
        prods = {m.lower() for m in _CD_PROD_RE.findall(piece)}
        if not prods or _FLIP_WORD_RE.search(piece):
            continue
        if _CD_WIN_RE.search(piece) or (len(prods) >= 2 and _CD_VS_RE.search(piece)):
            return True
    return False


def mentions_cooldown(text) -> bool:
    t = str(text or "")
    return bool(CD_RE.search(t) or CD_CRAFT_RE.search(t) or CD_REAGENT_RE.search(t) or compares_cooldowns(t))


def strip_cooldown(text, drop=mentions_cooldown) -> str:
    """Free text without the clauses that push cooldown crafts (or match drop; '' when nothing else is left)."""
    tok = _CLAUSE_RE.split(str(text or ""))
    out, pend = "", None  # pend: the separator in front of the first dropped clause since the last kept one
    tail = False  # after a dropped cooldown clause: its dependent ", not / only / to ..." continuations go too
    for i in range(0, len(tok), 2):
        piece, sep = tok[i], (tok[i - 1] if i else "")
        if (not sep.strip() and not tok[max(0, i - 2)].rstrip().endswith(";")) or not _DEPENDENT_RE.match(piece):
            tail = False  # a new sentence or an independent clause ("add high-velocity ...")
        plus = _PLUS_RE.split(piece)
        if len(plus) > 1 and not tail and drop(piece):  # "Prioritize CDs + <=75g overnight + <=40g flips": the CD item goes
            rest = [x for x in plus if x.strip() and not drop(x)]
            piece = " + ".join(x.strip() for x in rest) if rest and len(rest) < len(plus) else piece
        if piece.strip() and not tail and not drop(piece):
            out += ((pend if pend is not None else sep) if out else "") + piece
            pend = None
            continue
        tail = tail or bool(piece.strip())
        if pend is None:
            pend = sep
    out = out.strip(" ,;")
    if out and str(text).rstrip().endswith(".") and out[-1] not in ".!?)":
        out += "."
    return out[:1].upper() + out[1:] if out else ""


# --------------------------------------------------------------------------- data gate


class Lookup:
    """Quant records by item id / normalized name, the overnight candidates and the cooldown products."""

    def __init__(self, latest: dict):
        self.latest = latest if isinstance(latest, dict) else {}
        self.by_id, by_name = tf._quant_by_name(self.latest)
        self.by_name = {k: r for k, (_i, r) in by_name.items()}
        self.ids = {k: i for k, (i, _r) in by_name.items()}
        oc = self.latest.get("overnight_candidates") if isinstance(self.latest.get("overnight_candidates"), dict) else {}
        self.oc = oc
        self.cands = [c for c in oc.get("candidates") or [] if isinstance(c, dict)]
        self.cd = cooldown_info(self.latest)

    def rec(self, iid=None, name=None) -> dict | None:
        r = self.by_id.get(iid) if isinstance(iid, int) else None
        return r or self.by_name.get(_norm(name))

    def item_id(self, iid=None, name=None) -> int | None:
        return iid if isinstance(iid, int) and not isinstance(iid, bool) else self.ids.get(_norm(name))

    def live_cands(self) -> list[dict]:
        """Fitted screener candidates that would also pass as a brief pick at their shown 0.01g prices
        (pick_reason "overnight"): the deterministic picks the capital plan and the playbook may name."""
        if not hasattr(self, "_live"):
            self._live = [c for c in self.cands if c.get("fits_overnight_budget") is not False
                          and not pick_reason("overnight", dict(c), self)]
        return self._live

    def cand(self, iid=None, name=None) -> dict | None:
        for c in self.cands:
            if (isinstance(iid, int) and c.get("item_id") == iid) or (name and _norm(c.get("item_name")) == _norm(name)):
                return c
        return None


def evidence(rec: dict | None, spd=None) -> dict:
    """What a pick's target and liquidity rest on: observations, days, sold/day and the observed median."""
    rec = rec if isinstance(rec, dict) else {}
    s = _num(spd)
    if s is None:
        s = _num((rec.get("liq") or {}).get("sold_per_day"))
    med, mw, mn = (rec.get("med7"), 7, rec.get("n7")) if _num(rec.get("med7")) else (rec.get("med14"), 14, rec.get("n14"))
    return {"n": int(_num(rec.get("obs")) or 0), "d": int(_num(rec.get("days")) or 0),
            "spd": round(s, 1) if s is not None else None, "med": int(med) if _num(med) else None,
            "mw": mw if _num(med) else None, "mn": int(_num(mn) or 0)}


def gate(ev: dict, buy_c, sell_c, qty=1, net_unit_c=None) -> str | None:
    """First failed data-gate reason (GATE_ORDER), or None when the flip is backed by the data."""
    if ev["d"] < PF_MIN_DAYS or ev["n"] < PF_MIN_OBS:
        return "history"
    if ev["spd"] is None or ev["spd"] < PF_MIN_SPD:
        return "volume"
    buy, sell = _num(buy_c), _num(sell_c)
    if not buy or not sell or buy <= 0 or sell <= 0:
        return "price"
    if not ev["med"] or sell > ev["med"] * PF_TARGET_TOL + 1e-9:
        return "target"
    net = _num(net_unit_c)
    if net is None:
        net = sell * AH_KEEP - buy
    if net <= 0 or net / buy * 100.0 < PF_MIN_ROI_PCT - 1e-9:
        return "roi"
    if net * max(1, int(_num(qty) or 1)) / 10000.0 < PF_MIN_NET_G - 1e-9:
        return "net"
    return None


def ev_text(ev: dict | None) -> str:
    """'n20 · 7d · 3,052 sold/d · ≤ 7d med 0.54g (n7)' -- why a headline pick is trusted."""
    if not isinstance(ev, dict):
        return ""
    spd = ev.get("spd")
    spd_t = (f"{spd:,.0f}" if spd >= 10 else f"{spd:g}") if isinstance(spd, (int, float)) else "?"
    med = f" · ≤ {ev.get('mw')}d med {tf.g(ev['med'])} (n{ev.get('mn')})" if ev.get("med") else ""
    return f"n{ev.get('n', 0)} · {ev.get('d', 0)}d · {spd_t} sold/d{med}"


def _dep_unit(c: dict | None) -> float:
    return _num(((c or {}).get("trap") or {}).get("deposit_loss_unit")) or 0.0


def _qty_of(x: dict, *keys) -> int:
    sz = x.get("sizing") if isinstance(x.get("sizing"), dict) else None
    if sz and isinstance(sz.get("qty"), int):
        return sz["qty"]
    for k in keys:
        v = x.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if k == "batch_size":  # a bare number elsewhere (expected_profit) is gold, not a quantity
                return max(1, int(v))
            continue
        m = _QTY_RE.search(str(v or "")) or (_INT_RE.match(str(v or "")) if k == "batch_size" else None)
        if m:
            return max(1, int(m.group(1).replace(",", "")))
    return 1


def _g2c(v) -> float | None:
    p = tf._parse_g(v)
    return p * 10000.0 if p is not None and p > 0 else None


def _check(x: dict, look: "Lookup", name, buy_c, sell_c, qty, iid=None) -> str | None:
    """Data gate of a pick at the prices it SHOWS (net after the cut and the screener's deposit loss); "ev" on pass."""
    c = look.cand(iid, name)
    ev = evidence(look.rec(iid if isinstance(iid, int) else (c or {}).get("item_id"), name), (c or {}).get("sold_per_day"))
    why = gate(ev, buy_c, sell_c, qty, (sell_c * AH_KEEP - buy_c - _dep_unit(c)) if buy_c and sell_c else None)
    if not why:
        x["ev"] = ev
    return why


def pick_reason(section: str, x: dict, look: "Lookup") -> str | None:
    """Why a brief pick (section top_actions / flip_candidates / overnight) is not a data-backed pure flip, or None.
    The one gate apply() and the deterministic picks (flip_actions, the rule-based brief) share, so a rule-based pick
    always survives the post-filter."""
    if is_cooldown_play(x, look.cd):
        return "cooldown"
    if section == "top_actions":
        if str(x.get("category") or "").lower() not in FLIP_CATEGORIES:
            return "not_flip"
        return _check(x, look, x.get("item_name"), _g2c(x.get("max_buy") if x.get("max_buy") is not None else x.get("buy_target")),
                      _g2c(x.get("target_sell") if x.get("target_sell") is not None else x.get("sell_target")),
                      _qty_of(x, "batch_size", "expected_profit"), x.get("item_id"))
    if section == "flip_candidates":
        return _check(x, look, x.get("item"), _g2c(x.get("buy_below")), _g2c(x.get("target_sell")), _qty_of(x, "batch_size"), x.get("item_id"))
    return _check(x, look, x.get("item_name"), (_num(x.get("buy_max_g")) or 0) * 10000, (_num(x.get("relist_target_g")) or 0) * 10000,
                  int(_num(x.get("suggested_qty")) or 1), x.get("item_id"))


# --------------------------------------------------------------------------- deterministic overnight picks


def finalize(latest: dict, bankroll_g: float | None = None) -> dict:
    """Data-gate the screener's overnight candidates (cooldown crafts and unbacked picks move to
    overnight_candidates["data_gated"], counted in stats["data_gate"]), attach "ev" evidence to the survivors and
    re-fit the overnight allocation. Idempotent. Returns stats["data_gate"]."""
    oc = (latest or {}).get("overnight_candidates")
    if not isinstance(oc, dict):
        return {}
    look = Lookup(latest)
    gated = [x for x in oc.get("data_gated") or [] if isinstance(x, dict)]
    seen = {(x.get("item_id") or _norm(x.get("item_name"))) for x in gated}
    kept = []
    for c in oc.get("candidates") or []:
        if not isinstance(c, dict):
            continue
        ev = evidence(look.rec(c.get("item_id"), c.get("item_name")), c.get("sold_per_day"))
        if is_cooldown_play(c, look.cd):
            why = "cooldown"
        else:
            qty = int(_num(c.get("suggested_qty")) or 1)
            net_u = (_num(c.get("est_net_profit_g")) * 10000.0 / qty) if _num(c.get("est_net_profit_g")) is not None else None
            why = gate(ev, c.get("buy_max_copper") or (_num(c.get("buy_max_g")) or 0) * 10000,
                       c.get("relist_target_copper") or (_num(c.get("relist_target_g")) or 0) * 10000, qty, net_u)
        if why:
            key = c.get("item_id") or _norm(c.get("item_name"))
            if key not in seen:
                seen.add(key)
                gated.append({"item_id": c.get("item_id"), "item_name": c.get("item_name"), "why": why,
                              "net_g": c.get("est_net_profit_g"), "ev": ev})
            continue
        c["ev"] = ev
        kept.append(c)
    stats = oc.setdefault("stats", {})
    oc["candidates"] = kept
    oc["data_gated"] = gated[:40]
    counts: dict[str, int] = {}
    for x in gated:
        counts[x["why"]] = counts.get(x["why"], 0) + 1
    stats["data_gate"] = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    stats["candidates_returned"] = len(kept)
    tf._reallocate(oc, bankroll_g if bankroll_g else (tf._pos(oc.get("bankroll_g")) or tf.BANKROLL_G))
    return stats["data_gate"]


def flip_actions(latest: dict, limit: int = MAX_ACTIONS) -> list[dict]:
    """Deterministic pure-flip top actions that pass the data gate: fitted overnight candidates (screener order),
    then trap-checked quant flips you can buy now (quant buy <= live min) by total net. Each action is also gated
    as shown (pick_reason at its 0.01g prices, the way apply() judges it), so it survives the post-filter."""
    look = Lookup(latest)
    out, seen = [], set()
    sell_win = look.oc.get("sell_window_ct") or "Morning/Prime 10 AM–7 PM CT"
    for c in look.cands:
        if c.get("fits_overnight_budget") is False or is_cooldown_play(c, look.cd):
            continue
        qty = int(_num(c.get("suggested_qty")) or 0)
        buy, sell = _num(c.get("buy_max_copper")), _num(c.get("relist_target_copper"))
        if qty < 1 or not buy or not sell:
            continue
        est = _num(c.get("est_net_profit_g"))  # the screener's deposit- and book-adjusted net
        net_u = est * 10000.0 / qty if est is not None else sell * AH_KEEP - buy - _dep_unit(c)
        ev = evidence(look.rec(c.get("item_id"), c.get("item_name")), c.get("sold_per_day"))
        if gate(ev, buy, sell, qty, net_u):
            continue
        seen.add(c.get("item_id"))
        out.append(_action(c.get("item_name"), c.get("item_id"), buy, sell, qty, net_u, ev, "10 PM–2 AM CT", sell_win,
                           c.get("relist_duration") or "12h", c.get("confidence") or "medium", c.get("sizing")))
    quant = []
    for iid, rec in look.by_id.items():
        tg = rec.get("targets") or {}
        t = rec.get("trap") if isinstance(rec.get("trap"), dict) else {}
        sz = rec.get("sizing") if isinstance(rec.get("sizing"), dict) else {}
        if iid in seen or rec.get("strategy") != "Flips" or t.get("v") not in ("ok", "warn") or tg.get("buy_now") is not True \
                or not isinstance(tg.get("buy"), int) or not isinstance(tg.get("sell"), int) or not isinstance(sz.get("qty"), int) \
                or sz["qty"] < 1 or is_cooldown_play({"item_name": rec.get("name")}, look.cd):
            continue
        net_u = tg["sell"] * AH_KEEP - tg["buy"]
        ev = evidence(rec)
        if gate(ev, tg["buy"], tg["sell"], sz["qty"], net_u):
            continue
        conf = {"high": "high", "medium": "medium"}.get(rec.get("conf_band"), "low")
        quant.append((net_u * sz["qty"], _action(rec.get("name"), iid, tg["buy"], tg["sell"], sz["qty"], net_u, ev,
                                                  "Now (live min ≤ buy)", "Peak 7 PM–1 AM CT", "1–3d", conf, sz)))
    out += [a for _n, a in sorted(quant, key=lambda x: -x[0])]
    return [a for a in out if not pick_reason("top_actions", a, look)][:limit]


def _action(name, iid, buy, sell, qty, net_u, ev, buy_win, sell_win, hold, conf, sz) -> dict:
    tot = net_u * qty / 10000.0
    a = {"title": f"Flip {name}", "item_name": str(name or ""), "category": "flip",
         "max_buy": f"{buy / 10000:.2f}g", "target_sell": f"{sell / 10000:.2f}g",
         "expected_profit": f"{tot:.2f}g net ({qty:,}u, {net_u / buy * 100:+.0f}% ROI)", "batch_size": f"{qty:,} units",
         "buy_window": buy_win, "sell_window": sell_win, "hold_time": hold, "confidence": conf,
         "roi_note": f"Deterministic data-gated flip: {ev_text(ev)}.", "ev": ev, "src": "rule"}
    a["buy_target"], a["sell_target"], a["posting_window"] = a["max_buy"], a["target_sell"], sell_win
    if isinstance(iid, int):
        a["item_id"] = iid
    if isinstance(sz, dict):
        a["sizing"] = sz
    return a


HOLD_ACTION = {"title": "No pure flip passes the data gate — hold gold", "item_name": "", "category": "timing",
               "max_buy": "—", "target_sell": "—", "expected_profit": "0g (wait for the next scan)", "batch_size": "—",
               "buy_window": "", "sell_window": "Next scan", "hold_time": "—", "confidence": "low",
               "roi_note": "Every candidate missed the history / sold-per-day / median-target / profit gate.", "src": "rule"}


# --------------------------------------------------------------------------- Gemini brief


def apply(analysis: dict, latest: dict) -> dict:
    """Pure-flip post-filter of a (trap-filtered) Gemini or rule-based brief. Idempotent."""
    if not isinstance(analysis, dict):
        return analysis
    look = Lookup(latest)
    pf = analysis.get("pure_flip") if isinstance(analysis.get("pure_flip"), dict) else {}
    items = [x for x in pf.get("items") or [] if isinstance(x, dict)]
    seen = {(x.get("s"), _norm(x.get("i"))) for x in items}

    def drop(section: str, name, why: str) -> None:
        key = (section, _norm(name))
        if key not in seen:
            seen.add(key)
            items.append({"s": section, "i": str(name or "")[:60], "r": why})

    kept = []
    for a in analysis.get("top_actions") or []:
        if not isinstance(a, dict):
            continue
        if a.get("src") == "rule" and not a.get("item_name"):
            continue  # an old hold placeholder: re-decided below
        why = pick_reason("top_actions", a, look)
        if why:
            drop("top_actions", a.get("item_name") or a.get("title") or "", why)
            continue
        kept.append(a)
    flips = []
    for x in analysis.get("flip_candidates") or []:
        if not isinstance(x, dict):
            continue
        why = pick_reason("flip_candidates", x, look)
        if why:
            drop("flip_candidates", x.get("item"), why)
            continue
        flips.append(x)
    picks = []
    for p in analysis.get("overnight_buy_before_bed") or []:
        if not isinstance(p, dict):
            continue
        why = pick_reason("overnight", p, look)
        if why:
            drop("overnight", p.get("item_name"), why)
            continue
        buy, sell = (_num(p.get("buy_max_g")) or 0) * 10000, (_num(p.get("relist_target_g")) or 0) * 10000
        qty = int(_num(p.get("suggested_qty")) or 1)
        c = look.cand(p.get("item_id"), p.get("item_name"))
        if c and _num(c.get("est_net_profit_g")) is not None and _num(c.get("suggested_qty")) \
                and abs((_num(c.get("buy_max_g")) or 0) * 10000 - buy) <= 50 and abs((_num(c.get("relist_target_g")) or 0) * 10000 - sell) <= 50:
            real = round(c["est_net_profit_g"] / c["suggested_qty"] * qty, 2)  # the screener's exact-copper net
        else:
            real = round((sell * AH_KEEP - buy - _dep_unit(c)) * qty / 10000.0, 2)
        if (_num(p.get("est_net_profit_g")) or 0) > real + 0.01:  # Gemini's own net is untrusted
            p.setdefault("paper_est_net_profit_g", p.get("est_net_profit_g"))
            p["est_net_profit_g"] = real
        picks.append(p)
    tf.allocate_overnight(picks, tf.overnight_allocation(look.oc))
    if not kept:
        kept = flip_actions(latest) or [dict(HOLD_ACTION)]
    analysis["top_actions"] = kept
    analysis["flip_candidates"] = flips
    analysis["overnight_buy_before_bed"] = picks
    _clean_text(analysis, kept, flips, picks, look, items)
    counts: dict[str, int] = {}
    for x in items:
        counts[x["r"]] = counts.get(x["r"], 0) + 1
    analysis["pure_flip"] = {"removed": dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))), "items": items[:40]}
    return analysis


def _clean_text(analysis: dict, kept: list, flips: list, picks: list, look: Lookup, items: list | None = None) -> None:
    """Hero / verdict / capital plan / playbook / pattern calls / watchouts without cooldown promotion (or cooldown
    margin comparisons); the hero names a kept pick, capital-plan buckets only name surviving picks, tiers stay about
    flips, and the playbook / pattern calls never tell you to buy an item the data gate removed (items: the removed
    {"s", "i", "r"} entries)."""
    removed = [x.get("i") for x in items or []]
    alive = {_norm(x.get("item_name") or x.get("item")) for x in kept + flips + picks + look.live_cands() if isinstance(x, dict)}
    gated = {}  # removed or screener-gated item -> first reason, unless it survived elsewhere
    for x in list(items or []) + [{"i": c.get("item_name"), "r": c.get("why")} for c in look.oc.get("data_gated") or [] if isinstance(c, dict)]:
        n = _norm(x.get("i"))
        if n and n not in alive and x.get("r") in GATE_ORDER:  # a cooldown removal never blocks flipping its output
            gated.setdefault(n, x["r"])
    mv = analysis.get("market_verdict") if isinstance(analysis.get("market_verdict"), dict) else {}
    analysis["market_verdict"] = mv
    names = [(_norm(x.get("item_name") or x.get("item")), x) for x in kept + flips + picks
             if isinstance(x, dict) and len(_norm(x.get("item_name") or x.get("item"))) >= 4]
    top = str(mv.get("top_play_now") or "")
    hit = next((x for n, x in names if re.search(r"(?<![a-z0-9'])" + re.escape(n) + r"(?![a-z0-9'])", _norm(top))), None)
    if mentions_cooldown(top) or not hit:
        first = kept[0]
        hit = first if first.get("item_name") else None
        mv.setdefault("paper_top_play_now", top)
        mv["top_play_now"] = f"{first['title']}: {first.get('expected_profit')}" if hit else first["title"]
    mv["ev"] = (hit or {}).get("ev")
    if not mv["ev"]:
        mv.pop("ev")
    for k, default in (("headline", "Pure flips only: buy below the observed median, relist after the 5% cut"), ("summary", "")):
        if mentions_cooldown(mv.get(k)):
            mv[k] = strip_cooldown(mv.get(k)) or default
    cp = analysis.get("capital_plan") if isinstance(analysis.get("capital_plan"), dict) else None
    if cp:
        allocs = [x for x in cp.get("allocations") or [] if isinstance(x, dict)]
        keep = [x for x in allocs if not (mentions_cooldown(x.get("bucket")) or mentions_cooldown(x.get("play")))]
        if not keep and allocs:
            keep = [{"bucket": "Pure flips (overnight + liquid)", "amount_gold": "150g",
                     "play": "Only data-gated flips: buy below the observed median, ≤22% of the bankroll per item",
                     "expected_return": "see the picks", "risk": "medium"}]
        cp["allocations"] = _clean_allocations(keep, kept, flips, picks, look, removed)
        for k, default in (("tier_250g", "Pure flips first: ≤22% of the bankroll per item, ≤60% overnight."),
                           ("tier_500g", ""), ("tier_1000g", ""),
                           ("scale_up_rule", "Scale flip size with the bankroll; never more than 22% per item.")):
            if _tier_drop(cp.get(k)):  # tiers stay about flips: no cooldown and no "add ... crafts" clause
                cp[k] = strip_cooldown(cp.get(k), _tier_drop) or default
    if isinstance(analysis.get("cycle_timing_playbook"), list):
        analysis["cycle_timing_playbook"] = [t for t in (_clean_phase(t, look, alive, gated) for t in analysis["cycle_timing_playbook"]) if t]
    if isinstance(analysis.get("pattern_calls"), list):
        analysis["pattern_calls"] = [p for p in (_clean_call(p, gated) for p in analysis["pattern_calls"]) if p]
    if isinstance(analysis.get("watchouts"), list):
        # observed facts stay ("Felcloth surged +65% in 7d"); the cooldown advice attached to them goes
        ws = [strip_cooldown(w) if mentions_cooldown(w) else w for w in analysis["watchouts"] if isinstance(w, str)]
        analysis["watchouts"] = [w for w in ws if w]
    if mentions_cooldown(analysis.get("flip_market_note")):
        analysis["flip_market_note"] = strip_cooldown(analysis.get("flip_market_note"))


def _tier_drop(text) -> bool:
    return mentions_cooldown(text) or bool(NOT_FLIP_RE.search(str(text or "")))


_BUY_ADVICE_RE = re.compile(r"\b(?:buy|flip|stock\s?up|stockpile|accumulate)\b", re.I)
_NO_BUY_RE = re.compile(r"\b(?:avoid|not|never|don't|skip|no)\b", re.I)


def _clean_call(p, gated: dict | None = None) -> dict | None:
    """A pattern call without cooldown-craft advice: the observed signal stays, a cooldown action clause goes; the
    call is dropped when it is about a cooldown craft itself or nothing but cooldown advice is left. A buy / flip
    action on an item the data gate removed (gated: norm name -> reason) says it is held back instead."""
    if not isinstance(p, dict) or CD_RE.search(str(p.get("item") or "")):
        return None
    for k in ("signal", "action"):
        if mentions_cooldown(p.get(k)):
            p[k] = strip_cooldown(p.get(k))
    why = (gated or {}).get(_norm(p.get("item")))
    act = str(p.get("action") or "")
    if why and _BUY_ADVICE_RE.search(act) and not _NO_BUY_RE.search(act):
        p.setdefault("paper_action", act)
        p["action"] = f"Not a pick: held back by the data gate ({DROP_LABEL[why]})."
    return p if str(p.get("signal") or "").strip() else None


def _clean_phase(t, look: "Lookup", alive: set | frozenset = frozenset(), gated: dict | None = None) -> dict | None:
    """A cycle-timing playbook entry without cooldown phases / windows / reagent targets: the targets list loses its
    cooldown pieces ("Mooncloth reagents") and, in a buy phase, the tracked cooldown reagents (Felcloth, Arcane
    Crystal, Thorium Bar, ...) that are not a surviving flip pick (alive) and the items the data gate removed
    (gated); the rationale loses the clauses about cooldowns (unless the clause also names a kept target). None
    when no target is left."""
    if not isinstance(t, dict) or str(t.get("phase") or "").lower() == "cooldown" or mentions_cooldown(t.get("window")):
        return None
    cds = list(look.cd.items()) + [("mooncloth", {"felcloth"})]
    reagents = {r for _p, rs in cds for r in rs if r not in alive}
    buy = str(t.get("phase") or "").lower() == "buy"
    targets = str(t.get("targets") or "")
    pieces = [x for x in _LIST_RE.split(targets) if x and x.strip()]
    def reagent(x) -> bool:  # "Arcane Crystals" is the Arcane Crystal reagent
        n = _norm(x)
        return any(m in reagents or m in (gated or {}) for m in (n, n[:-1] if n.endswith("s") else n))

    kept = [x for x in pieces if not mentions_cooldown(x) and not (buy and reagent(x))]
    if not kept:
        return None
    gone = set()
    for x in pieces:
        if x not in kept:
            gone.add(_norm(x))
            for prod, rs in cds:
                if prod.split()[0] in _norm(x):
                    gone |= {prod, prod.split()[0]} | {r for r in rs if r not in alive}
    if len(kept) < len(pieces):
        t["targets"] = ", ".join(x.strip() for x in kept)
    kept_n = [_norm(x) for x in kept]

    def about_gone(piece) -> bool:
        n = _norm(piece)
        return mentions_cooldown(piece) or (any(g and re.search(r"\b" + re.escape(g) + r"\b", n) for g in gone)
                                            and not any(k and k in n for k in kept_n))

    if any(about_gone(x) for x in _CLAUSE_RE.split(str(t.get("rationale") or ""))[::2]):
        t["rationale"] = strip_cooldown(t.get("rationale"), about_gone)
    return t


_ALLOC_HOLD = "No pick in this bucket passed the data gate: keep the gold in reserve"
_RESERVE_RE = re.compile(r"\b(?:reserve|buffer|cash|savings|repairs?|deposits?)\b", re.I)


def _name_re(n: str) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9'])" + re.escape(n) + r"s?(?![a-z0-9'])")


def _clean_allocations(allocs: list, kept: list, flips: list, picks: list, look: "Lookup", removed: list | None = None) -> list:
    """Capital-plan buckets whose play names ONLY picks that survived the pure-flip gate. A play is split into its
    list pieces; a piece is kept only when it names a surviving pick (overnight pick, fitted screener candidate that
    passes at its shown prices, top action or flip candidate; a 'Waylaid Crate: ...' family by its prefix, unless
    that family has a removed or gated pick). Pieces naming a removed item or nothing at all ("Clean Trap-Shield crates", "dynamite") go; a
    bucket left without picks names the surviving picks of its kind not named by another bucket (overnight ->
    overnight picks, else flips), or holds the gold in reserve. A rewritten bucket shows "see the picks" instead of
    the brief's (now stale) expected return. A reserve / buffer bucket that names no item is not a pick list and
    stays. Deterministic and idempotent."""
    def names_of(xs) -> list[str]:
        out = []
        for x in xs:
            if not isinstance(x, dict):
                continue
            n = str(x.get("item_name") or x.get("item") or "").strip()
            if n and n not in out:
                out.append(n)
        return out

    over = names_of(picks + look.live_cands())
    flip = names_of([a for a in kept if a.get("item_name")] + flips)
    def keys(n) -> set[str]:  # the name and its family prefix ("Waylaid Crate: Apprentice Parts" -> "waylaid crate")
        return {_norm(n), _norm(str(n or "").split(":")[0])}

    alive_full = {_norm(n) for n in over + flip}
    alive: set[str] = set()
    for n in over + flip:
        alive |= keys(n)
    known: set[str] = set(look.by_name)
    for n in [r.get("name") for r in look.by_id.values()] + [c.get("item_name") for c in look.cands] \
            + [x.get("item_name") for x in look.oc.get("data_gated") or [] if isinstance(x, dict)] + list(removed or []):
        known |= keys(n)
    # a family prefix alone ("Waylaid Crates") is a survivor only when no member of it was removed or gated
    alive_l = sorted((k for k in alive if len(k) >= 4 and (k in alive_full or k not in known)), key=len, reverse=True)

    def survives(piece: str) -> bool:
        n = _norm(piece)
        return any(k in n and _name_re(k).search(n) for k in alive_l)

    def names_item(piece: str) -> bool:
        n = _norm(piece)
        return any(k in n and _name_re(k).search(n) for k in known if len(k) >= 4)

    out, named = [], set()
    for x in allocs:
        play = str(x.get("play") or "")
        if play == _ALLOC_HOLD or (play and play.split(", ") == [n for n in play.split(", ") if _norm(n) in alive_full]):
            named |= {_norm(p) for p in play.split(", ")}
            out.append(x)  # already a plain list of surviving picks (or the hold line): idempotent
            continue
        pieces = [p.strip() for p in _LIST_RE.split(play) if p and p.strip()]
        if _RESERVE_RE.search(str(x.get("bucket") or "")) and not any(names_item(p) or survives(p) for p in pieces):
            out.append(x)  # a reserve bucket ("Keep for Tue reset dips"), not a pick list
            continue
        left = [p for p in pieces if survives(p)]
        if left == pieces and pieces:
            named |= {_norm(p) for p in pieces}
            out.append(x)
            continue
        x["paper_play"] = x.get("paper_play") or play
        x["play"] = ", ".join(left)
        x["expected_return"] = "see the picks"
        named |= {_norm(p) for p in left}
        out.append(x)
    for x in out:
        if x.get("play"):
            continue
        pool = over if "overnight" in _norm(x.get("bucket")) else flip
        fill = [n for n in pool if not any(_name_re(_norm(n)).search(m) for m in named)][:4]
        named |= {_norm(n) for n in fill}
        x["play"] = ", ".join(fill) if fill else _ALLOC_HOLD
        x["expected_return"] = "see the picks" if fill else "0g"
    return out


def removed_total(latest: dict, analysis: dict | None) -> dict[str, int]:
    """Data-gate + cooldown removals by reason across the screener and the brief (for reports)."""
    out: dict[str, int] = {}
    for src in (((latest or {}).get("overnight_candidates") or {}).get("stats") or {}).get("data_gate") or {}, \
            ((analysis or {}).get("pure_flip") or {}).get("removed") or {}:
        for k, v in src.items():
            out[k] = out.get(k, 0) + int(v)
    return out
