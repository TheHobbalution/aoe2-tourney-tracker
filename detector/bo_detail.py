"""Build-order detail per player, split by age, for the tracker's build comparison (Jacob, 26 Nov).

What the replay gives and what is estimated here:
- Villagers per resource is an ESTIMATE. The replay has the commands, not what each villager is doing. A villager
  counts on a resource from the last command that sends it there: right-click on a tree / mine / berries / sheep /
  hunt, building a farm, mill, lumber or mining camp (the builder starts gathering next to it), or the Town Center's
  rally point when it is born (a new villager has no id in the replay until it is first commanded). Villagers that
  die, go idle on their own, or switch by themselves (berries run out, sheep eaten) can't be seen.
- Villager and army counts are units TRAINED by a time: queued commands run one after another per building with the
  game's train times. Cancelled units and queues the game refused (no resources) can't be seen, so counts and
  building busy time lean high (idle leans low).
- Production building idle: a Barracks / Archery Range / Stable counts from when it was finished (placement matched to
  the building by object id order, + build time for its builders), until the end of the age or the game. If no
  placement matches, from its first unit queued.
- Farms = farm placements (BUILD commands). Eco upgrades = first click.
"""
import json
import os
import re
from collections import Counter, defaultdict

import eapm_detail as ED          # noqa: F401  (patches MOVE/ORDER unit ids)
import aoe2_replay_stats as S

HERE = os.path.dirname(os.path.abspath(__file__))
try:
    with open(os.path.join(HERE, "aoe_names.json"), encoding="utf-8") as fh:
        OBJ = {int(k): v for k, v in (json.load(fh).get("objects") or {}).items() if isinstance(v, str)}
except (OSError, ValueError):
    OBJ = {}

VILS = S.VILLAGERS
FARM, MILL, LUMBER, MINING = 50, 68, 562, 584
BLD_TYPE = {"A": 87, "B": 12, "S": 101}     # Archery Range, Barracks, Stable
FEUDAL, CASTLE, IMPERIAL = 101, 102, 103
# economy upgrades compared on the site (first click, seconds)
ECO_UPS = (22, 213, 249, 202, 203, 221, 14, 13, 12, 55, 182, 278, 279)


def res_kind(type_id):
    """f / w / g / s for an object type a villager gathers from; 'x' for fish (fishing ships, not villagers)."""
    n = OBJ.get(type_id) or ""
    if not n:
        return None
    if re.search(r"Fish|Dorado|Perch|Snapper|Tuna|Salmon|Marlin", n):
        return "x"
    if n.startswith("Tree") and "Stump" not in n and "Dead" not in n:
        return "w"
    if n == "Gold Mine" or n.startswith("Gold Mine"):
        return "g"
    if n.startswith("Stone Mine"):
        return "s"
    if ED.RES_NAME.search(n) and type_id in ED.RES_TYPES:
        return "f"
    if type_id in (FARM, MILL) or n in ("Farm", "Mill", "Fish Trap"):
        return "f"
    if type_id == LUMBER or n == "Lumber Camp":
        return "w"
    return None


# which building trains a unit (by name): A = Archery Range, B = Barracks, S = Stable
_A = re.compile(r"Archer|Crossbow|Arbalest|Skirmisher|Hand Cannon|Slinger|Genitour|Elephant Archer|Longbow|Chu Ko Nu|Rattan|Plumed|Kipchak|Mangudai|Conquistador|Camel Archer|Composite")
_S = re.compile(r"Scout|Light Cavalry|Hussar|Knight|Cavalier|Paladin|Camel|Steppe Lancer|Battle Elephant|Shrivamsha|Lancer|Hei Guang|Coustillier|Leitis|Magyar|Konnik|Boyar|Cataphract|Tarkan|Mameluke|Keshik|Monaspa")
_B = re.compile(r"Militia|Man-at-Arms|Swordsman|Two-Handed|Champion|Spearman|Pikeman|Halberdier|Eagle|Huskarl|Condottiero|Serjeant|Urumi|Karambit|Gbeto|Jaguar|Samurai|Shotel|Throwing Axe|Berserk|Woad|Teutonic|Kamayuk|Ghulam|Fire Lancer")


def unit_bld(uid):
    n = S.unit_name(uid)
    if _A.search(n) and "Cavalry Archer" not in n:
        return "A"
    if _B.search(n):
        return "B"
    if _S.search(n) and "Archer" not in n:
        return "S"
    if "Cavalry Archer" in n:
        return "A"
    return None


def _mmss_to_ms(v):
    try:
        parts = [int(x) for x in str(v).lstrip("~").split(":")]
    except ValueError:
        return None
    n = 0
    for x in parts:
        n = n * 60 + x
    return n * 1000


def _object_types(header):
    """instance id -> object type id, and position, for everything in the header (gaia and players)."""
    types, pos, start_vils = {}, {}, defaultdict(set)
    for p in header.get("players") or []:
        num = p.get("number")
        for o in p.get("objects") or []:
            types[o["instance_id"]] = o["object_id"]
            if o.get("position"):
                pos[o["instance_id"]] = (o["position"]["x"], o["position"]["y"])
            nm = OBJ.get(o["object_id"]) or ""
            if num and num > 0 and (o["object_id"] in VILS or nm.startswith("Villager")):
                start_vils[num].add(o["instance_id"])
    return types, pos, start_vils


def _nearest_mine(pos, types, x, y):
    best, kind = None, None
    for i, (px, py) in pos.items():
        k = res_kind(types.get(i))
        if k in ("g", "s"):
            d = (px - x) ** 2 + (py - y) ** 2
            if best is None or d < best:
                best, kind = d, k
    return kind if best is not None and best < 100 else None


def player_bo(num, evs, game_ms, reached, types, pos, start_vils, seen_by=None):
    """reached: {101: ms, 102: ms, 103: ms} when each age was reached (missing = never)."""
    evs = sorted(evs, key=lambda e: e["t"])
    vil_ms = S.time_of("units", 83, 25) * 1000
    # ---- production model: one queue per building, units/techs in order
    busy, first, kind_of, idle = {}, {}, {}, defaultdict(list)
    out_v, out_u = [], []              # (done ms) villagers; (done ms, A/B/S) army
    tc_ids = set()
    dropped = [0]                      # villager queues the age-up timing shows were never made

    def job(b, t, dur):
        if b not in busy:
            busy[b] = first[b] = t
        if t > busy[b]:
            idle[b].append((busy[b], t))
        busy[b] = max(busy[b], t) + dur
        return busy[b]

    for e in evs:
        oids = e.get("object_ids") or []
        if not oids:
            continue
        typ = e["type"]
        if typ in ("DE_QUEUE", "QUEUE", "MULTIQUEUE") and e.get("unit_id") is not None:
            u = e["unit_id"]
            amt = max(e.get("amount") or 1, 0)
            if u in VILS:
                tc_ids.update(oids)
                for _ in range(amt):
                    b = min(oids, key=lambda o: busy.get(o, 0))
                    out_v.append((job(b, e["t"], vil_ms), b))
            else:
                k = unit_bld(u)
                dur = S.time_of("units", u, 30) * 1000
                for _ in range(amt):
                    b = min(oids, key=lambda o: busy.get(o, 0))
                    if k:
                        kind_of.setdefault(b, k)
                    d = job(b, e["t"], dur)
                    if k:
                        out_u.append((d, k))
        elif typ == "RESEARCH" and e.get("technology_id") is not None:
            tid = e["technology_id"]
            b = oids[0]
            if tid in (FEUDAL, CASTLE, IMPERIAL):
                r = reached.get(tid)
                if r is None or not (r - S.time_of("techs", tid, 130) * 1000 - 10000 <= e["t"] <= r):
                    continue       # refused / cancelled age click
                # The game says when the age was reached, so the research really started at r - research time.
                # A TC researches only once its queue is empty: villagers the model still had queued past that
                # moment were never made (refused for resources, or cancelled), so they're dropped (Jacob, 26 Nov).
                start = max(e["t"], r - S.time_of("techs", tid, 130) * 1000)
                if busy.get(b, 0) > start + 1000:
                    extra = [x for x in out_v if x[1] == b and x[0] > start + 1000]
                    for x in extra:
                        out_v.remove(x)
                    dropped[0] += len(extra)
                    busy[b] = start
                job(b, start, r - start)
            elif b in busy or b in tc_ids:
                job(b, e["t"], S.time_of("techs", tid, 25) * 1000)
    for b in busy:
        if busy[b] < game_ms:
            idle[b].append((busy[b], game_ms))
    out_v = [d for d, _ in out_v]

    # ---- when each Range / Barracks / Stable was finished (Jacob, 26 Nov). New objects get ids in creation order, so the
    # first time any id >= the building's id shows up in a command is just after it was placed (median 7 s on the saved
    # replays). Its placement = this player's latest unused placement of that type before then; finish = placement +
    # build time for the villagers on it. Idle counts from the finish instead of the first unit queued.
    if seen_by:
        for k, bid in BLD_TYPE.items():
            pl = [e for e in evs if e["type"] == "BUILD" and e.get("building_id") == bid]
            used = set()
            for b in sorted(x for x, kk in kind_of.items() if kk == k):
                u = seen_by(b)
                cand = [i for i, e in enumerate(pl) if e["t"] <= u + 1500 and i not in used]
                if not cand:
                    continue
                i = max(cand, key=lambda j: pl[j]["t"])
                used.add(i)
                e = pl[i]
                n = len(e.get("object_ids") or []) or 1
                n += len({o for x in evs if x["type"] == "ORDER" and x.get("target_id") == b and x["t"] < first[b]
                          for o in (x.get("object_ids") or []) if o not in (e.get("object_ids") or [])})
                fin = e["t"] + S.time_of("buildings", bid, 50) * 1000 * 3 / (n + 2)
                if fin < first[b]:
                    idle[b].insert(0, (fin, first[b]))
                    first[b] = fin

    # ---- age windows: D = start -> Feudal reached, F = Feudal -> Castle, C = Castle -> Imperial (or game end)
    edges = [0]
    for a in (FEUDAL, CASTLE, IMPERIAL):
        if a in reached:
            edges.append(reached[a])
        else:
            edges.append(game_ms)
            break
    wins = {}
    for key, a, b in zip(("D", "F", "C"), edges, edges[1:]):
        if b > a:
            wins[key] = (a, b, b < game_ms or (key == "D" and FEUDAL in reached) or (key == "F" and CASTLE in reached)
                         or (key == "C" and IMPERIAL in reached))

    # ---- villagers per resource (estimate)
    vil = {i: None for i in start_vils}      # villager id -> f/w/g/s/None
    anon = Counter()                          # born villagers not yet seen in a command, by rally kind
    rally = None
    learned = {}                              # target id -> type id (from rally points, which carry the type)
    born = sorted(out_v)
    timeline = []                             # (t, kind) changes are applied as we walk; sampled every 5 s
    acts = [(e["t"], 0, e) for e in evs] + [(t, 1, None) for t in born]
    acts.sort(key=lambda x: (x[0], x[1]))

    born_kinds = []                           # rally kind of each unseen villager, oldest first

    def take_anon():
        # an unseen villager gets its first command: guess it is the oldest unseen one
        if not born_kinds:
            return
        k = born_kinds.pop(0)
        anon[k] -= 1
        if anon[k] <= 0:
            del anon[k]

    not_vil = (set(types) - set(start_vils)) | tc_ids | set(busy)   # header objects (sheep, scout, TC), buildings
    army = set()

    def assign(i, k, is_vil):
        if i not in vil:
            if not is_vil or i in not_vil or i in army:
                return
            take_anon()
        vil[i] = k if k else vil.get(i)

    def counts(t):
        c = Counter(v for v in vil.values())
        c.update(anon)
        row = [c.get("f", 0), c.get("w", 0), c.get("g", 0), c.get("s", 0), c.get(None, 0)]
        # never more than the villagers trained by then: ids wrongly taken for villagers are scaled out
        n = start_n + sum(1 for d in born if d <= t)
        tot = sum(row)
        return [x * n / tot for x in row] if tot > n else row

    start_n = len(start_vils)
    samples = []
    nxt = 0
    last_sel = []
    for t, kind, e in acts:
        while nxt <= t and nxt <= game_ms:
            samples.append((nxt, counts(nxt)))
            nxt += 5000
        if kind == 1:
            anon[rally] += 1
            born_kinds.append(rally)
            continue
        typ = e["type"]
        oids = e.get("object_ids") or []
        if typ in ("ORDER", "MOVE", "BUILD", "STOP", "DELETE", "DE_ATTACK_MOVE", "PATROL", "FORMATION", "STANCE"):
            if oids:
                last_sel = oids
            else:
                oids = last_sel            # same units as the last command: the replay leaves the ids out
        if typ in ("DE_ATTACK_MOVE", "PATROL", "FORMATION", "STANCE", "GUARD", "FOLLOW"):
            army.update(i for i in oids if i not in vil)
        if typ == "GATHER_POINT":
            oids = [o >> 8 if o > 1 << 20 else o for o in oids]     # rally point ids come shifted 8 bits
            tt = e.get("target_type")
            if e.get("target_id") not in (None, -1) and tt not in (None, -1):
                learned[e["target_id"]] = tt
            k = res_kind(tt) if tt not in (None, -1) else None
            if oids and not tc_ids.intersection(oids) and tc_ids:
                continue          # rally point of another building
            rally = k if k != "x" else None
        elif typ == "ORDER":
            tid = e.get("target_id")
            tt = types.get(tid, learned.get(tid))
            k = res_kind(tt) if tt is not None else None
            if k == "x":
                continue
            for i in oids:
                if k:
                    assign(i, k, True)
        elif typ == "BUILD":
            b = e.get("building_id")
            k = None
            if b in (FARM, MILL):
                k = "f"
            elif b == LUMBER:
                k = "w"
            elif b == MINING:
                k = _nearest_mine(pos, types, e.get("x") or 0, e.get("y") or 0)
            for i in oids:
                assign(i, k, True)
        elif typ == "DELETE":
            for i in oids:
                vil.pop(i, None)
    while nxt <= game_ms:
        samples.append((nxt, counts(nxt)))
        nxt += 5000

    def avg(a, b):
        xs = [c for t, c in samples if a <= t < b]
        if not xs:
            return None
        return [round(sum(c[j] for c in xs) / len(xs), 1) for j in range(5)]

    def at(t):
        xs = [c for s, c in samples if s <= t]
        return [round(x) for x in xs[-1]] if xs else None

    farms = [e["t"] for e in evs if e["type"] == "BUILD" and e.get("building_id") == FARM]

    def idle_in(a, b):
        res = {}
        for bid, k in kind_of.items():
            f = first[bid]
            lo = max(a, f)
            if b <= lo:
                continue
            act = b - lo
            idl = sum(max(0, min(e2, b) - max(s2, lo)) for s2, e2 in idle[bid])
            r = res.setdefault(k, [0, 0, 0])
            r[0] += 1
            r[1] += round(act / 1000)
            r[2] += round(idl / 1000)
        return res

    def units_in(a, b):
        c = Counter(k for d, k in out_u if a <= d < b)
        return [c.get("A", 0), c.get("B", 0), c.get("S", 0)]

    w_out = {}
    for key, (a, b, full) in wins.items():
        w_out[key] = {k: v for k, v in {
            "v": avg(a, b),                                   # avg villagers on food, wood, gold, stone, unknown
            "ve": at(b - 1),                                  # same, at the end of the age
            "vn": start_n + sum(1 for d in born if d < b),    # villagers alive-ish at the end (trained, deaths unseen)
            "fm": sum(1 for x in farms if a <= x < b),
            "u": units_in(a, b),                              # army trained: range, barracks, stable
            "i": idle_in(a, b),                               # {A/B/S: [buildings, seconds in use, seconds idle]}
            "full": 1 if full else 0,                         # 0 = game ended before the age did
        }.items() if v not in (None, {})}
    t_out = {}
    for mins in (10, 15, 20):
        T = mins * 60000
        if T > game_ms:
            break
        t_out[str(mins)] = {"vn": start_n + sum(1 for d in born if d < T), "fm": sum(1 for x in farms if x < T),
                            "u": units_in(0, T), "v": at(T)}
    eco = {}
    for e in evs:
        if e["type"] == "RESEARCH" and e.get("technology_id") in ECO_UPS:
            eco.setdefault(str(e["technology_id"]), round(e["t"] / 1000))
    return {"w": w_out, "t": t_out, "e": eco, "vx": dropped[0]}


def detail(path, reached_by_pid=None):
    """{profile_id: bo dict}. reached_by_pid: {profile_id: {'Feudal': 'mm:ss', ...}} reached times (from the stats)."""
    with open(path, "rb") as fh:
        raw = fh.read()
    header, evs, _chat, _sync, game_ms = S.read_events(raw)
    types, pos, start_vils = _object_types(header)
    # first time each object id appears in any command; ids are given out in creation order
    seen = {}
    for e in evs:
        ids = list(e.get("object_ids") or [])
        if e["type"] == "GATHER_POINT":
            ids = [o >> 8 if o > 1 << 20 else o for o in ids]
        if e.get("target_id") not in (None, -1):
            ids.append(e["target_id"])
        for o in ids:
            if 0 < o < 500000:
                seen.setdefault(o, e["t"])
    keys = sorted(seen)
    upto, m = [0] * len(keys), float("inf")
    for i in range(len(keys) - 1, -1, -1):
        m = min(m, seen[keys[i]])
        upto[i] = m
    import bisect

    def seen_by(oid):
        i = bisect.bisect_left(keys, oid)
        return upto[i] if i < len(keys) else float("inf")
    out = {}
    for dp in (header.get("de") or {}).get("players") or []:
        num, pid = dp.get("number"), dp.get("profile_id")
        if not num or num < 1 or pid in (None, 4294967295):
            continue
        ages = (reached_by_pid or {}).get(pid) or {}
        reached = {}
        for tid, nm in ((FEUDAL, "Feudal"), (CASTLE, "Castle"), (IMPERIAL, "Imperial")):
            ms = _mmss_to_ms(ages.get(nm)) if ages.get(nm) else None
            if ms is not None:
                reached[tid] = ms
        pe = [e for e in evs if e.get("player") == num]
        try:
            out[pid] = player_bo(num, pe, game_ms, reached, types, pos, start_vils.get(num, set()), seen_by)
        except Exception as ex:  # noqa: BLE001
            print("  build detail failed for", pid, ex, flush=True)
    return out


if __name__ == "__main__":
    import sys
    rb = json.loads(sys.argv[2]) if len(sys.argv) > 2 else None
    for pid, v in detail(sys.argv[1], rb).items():
        print(pid, json.dumps(v))
