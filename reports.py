"""
Excel reports (openpyxl).

Row order: groups by role (guild master -> officers -> raid leaders ->
members -> ...); inside a group players who met their norm come first
(green), then "almost" (yellow), then the rest (red); ties are broken by
points, descending. Every group starts with a header row with counters.
"""

import os
from collections import Counter

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import config
import database as db
import months


def _fill(color: str) -> PatternFill:
    return PatternFill(start_color=color, end_color=color, fill_type="solid")


FILL_GREEN, FILL_YELLOW, FILL_RED = _fill("00FF00"), _fill("FFFF00"), _fill("FF0000")
FILL_BLUE, FILL_PURPLE, FILL_TEAL = _fill("00B0F0"), _fill("7030A0"), _fill("00CED1")
FILL_GROUP, FILL_HEADER = _fill("D9D9D9"), _fill("305496")

STATUS_GREEN, STATUS_YELLOW, STATUS_RED, STATUS_NONE = 0, 1, 2, 3
STATUS_LABELS = {STATUS_GREEN: "✅ Норма", STATUS_YELLOW: "🟡 Почти",
                 STATUS_RED: "🔴 Не набрана", STATUS_NONE: "— без нормы"}
STATUS_FILLS = {STATUS_GREEN: FILL_GREEN, STATUS_YELLOW: FILL_YELLOW, STATUS_RED: FILL_RED}
NEAR_NORM_RATIO = 0.4  # "almost" = at least 40 % of the norm

REPORT_GROUPS = [
    ("GM", "👑 Глава гильдии"),
    ("OFFICER", "🛡 Офицеры"),
    ("RL", "⚔ Рейд-лидеры"),
    ("MEMBER", "👥 Участники"),
    ("PRIME", "⭐ Прайм"),
    ("RECRUITER", "📋 Рекрутеры"),
    ("VACATION", "🏖 Отпуск"),
    ("OTHER", "❔ Без гильдейской роли"),
    ("LEFT_SERVER", "🚪 Покинули сервер"),
    ("RENTOR", "🏠 Ренторы"),
]
_GROUP_KEYS = {key for key, _ in REPORT_GROUPS}


def norm_status(points: int, norm: int) -> int:
    if not norm or norm <= 0:
        return STATUS_NONE
    if points >= norm:
        return STATUS_GREEN
    if points >= norm * NEAR_NORM_RATIO:
        return STATUS_YELLOW
    return STATUS_RED


def _get(row, key, default=0):
    return row[key] if key in row.keys() and row[key] is not None else default


def _report_group(row) -> str:
    if str(row["user_id"]) == str(config.GUILD_MASTER_ID):
        return "GM"
    role = row["role"] or "OTHER"
    return role if role in _GROUP_KEYS else "OTHER"


def _row_fill(group: str, status: int):
    if group in ("GM", "OFFICER", "RL"):
        return FILL_BLUE
    if group == "RECRUITER":
        return FILL_TEAL
    if group == "RENTOR":
        return FILL_PURPLE
    if group in ("MEMBER", "PRIME"):
        return STATUS_FILLS.get(status)
    return None


def group_users(users, present_ids: set[str] | None = None):
    """
    Sort players into report groups. ``present_ids`` (optional) drops everyone
    who is no longer on the server – used for the "clean" report.
    """
    groups = {key: [] for key, _ in REPORT_GROUPS}
    for u in users:
        if present_ids is not None and str(u["user_id"]) not in present_ids:
            continue
        points = _get(u, "current_points")
        norm = 0 if u["role"] == "RENTOR" else _get(u, "min_points")
        groups[_report_group(u)].append((norm_status(points, norm), points, norm, u))
    for rows in groups.values():
        rows.sort(key=lambda t: (t[0], -t[1], (t[3]["nickname"] or "").lower()))
    return [(key, title, groups[key]) for key, title in REPORT_GROUPS if groups[key]]


def _write_stats_sheet(ws, users, *, detailed: bool, user_logs=None, present_ids=None):
    acts = [(ch["name"], ch["label"]) for ch in config.CHANNELS_CONFIG.values()]
    # Removed channels appear only if this month actually has data for them.
    acts += [(name, label) for name, label in config.LEGACY_CHANNELS.items() if any(_get(u, name) for u in users)]
    act_cols = [name for name, _ in acts]
    headers = ["ID", "Ник", "Роль", "Очки/Норма", "Статус", "Вступление"] + [label for _, label in acts] + ["Сборы"]
    ncols, first_act = len(headers), 7
    wrap_top = Alignment(wrap_text=True, vertical="top")

    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = FILL_HEADER
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.freeze_panes = "C2"

    for key, title, rows in group_users(users, present_ids):
        line = f"{title} — {len(rows)} чел."
        if any(norm > 0 for _, _, norm, _ in rows):
            cnt = Counter(st for st, _, _, _ in rows)
            line += f"     ✅ {cnt[STATUS_GREEN]}   🟡 {cnt[STATUS_YELLOW]}   🔴 {cnt[STATUS_RED]}"
        ws.append([line])
        r = ws.max_row
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=ncols)
        head = ws.cell(row=r, column=1)
        head.font, head.fill = Font(bold=True, size=12), FILL_GROUP
        head.alignment = Alignment(vertical="center")
        ws.row_dimensions[r].height = 20

        for status, points, norm, u in rows:
            uid = u["user_id"]
            if detailed:
                logs = user_logs.get(uid, {})
                values = ["\n".join(logs.get(c, [])) for c in act_cols]
                leads = "\n".join(logs.get("leads", []))
            else:
                values = [_get(u, c) for c in act_cols]
                leads = _get(u, "leads")
            role_label = "GM" if key == "GM" else (u["role"] or "")
            ws.append([uid, u["nickname"], role_label, f"{points}/{norm}", STATUS_LABELS[status],
                       u["join_date"], *values, leads])
            r = ws.max_row
            fill = _row_fill(key, status)
            for ci in range(1, ncols + 1):
                cell = ws.cell(row=r, column=ci)
                if fill:
                    cell.fill = fill
                if ci >= first_act:
                    cell.alignment = wrap_top
            status_cell = ws.cell(row=r, column=5)
            status_cell.font = Font(bold=True)
            if status in STATUS_FILLS:
                status_cell.fill = STATUS_FILLS[status]
            if detailed:
                n = max([len(logs.get(c, [])) for c in act_cols] + [len(logs.get("leads", [])), 1])
                ws.row_dimensions[r].height = min(15 * n, 409)

    for letter, width in {"A": 20, "B": 24, "C": 12, "D": 11, "E": 14, "F": 12}.items():
        ws.column_dimensions[letter].width = width
    for ci in range(first_act, ncols + 1):
        ws.column_dimensions[get_column_letter(ci)].width = 45 if detailed else 10


def _read(db_path: str, query: str):
    with db.open_sync(db_path, rows=True) as conn:
        return conn.execute(query).fetchall()


def create_excel_report(db_path: str, out_filename: str, present_ids: set[str] | None = None) -> str:
    """Detailed report with a link to every counted event post."""
    users = _read(db_path, "SELECT * FROM members")
    user_logs = {}
    for row in _read(db_path, "SELECT * FROM attendance_logs"):
        link = f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{row['message_id']}"
        bucket = "leads" if row["is_lead"] == 1 else row["event_type"]
        user_logs.setdefault(row["user_id"], {}).setdefault(bucket, []).append(link)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Guild Stats Detailed"
    _write_stats_sheet(ws, users, detailed=True, user_logs=user_logs, present_ids=present_ids)
    wb.save(out_filename)
    return out_filename


def create_summary_excel(db_path: str, out_filename: str) -> str:
    """Short report: counts per activity, no links."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Guild Summary (Counts)"
    _write_stats_sheet(ws, _read(db_path, "SELECT * FROM members"), detailed=False)
    wb.save(out_filename)
    return out_filename


def update_archive_files(year: int, month: int, present_ids: set[str] | None = None) -> bool:
    """
    Rebuild the three Excel files of a month archive from its draft database.
    ``present_ids`` = current server members for the "clean" report
    (None: the clean report is not filtered).
    Blocking and slow – call it through asyncio.to_thread from async code.
    """
    paths = months.archive_paths(year, month)
    if not os.path.exists(paths["draft_db"]):
        return False
    create_excel_report(paths["draft_db"], paths["full_xl"])
    create_excel_report(paths["draft_db"], paths["clean_xl"], present_ids=present_ids)
    create_summary_excel(paths["draft_db"], paths["summary_xl"])
    return True


def member_ids(guild) -> set[str]:
    """IDs of everyone currently on the server (for the clean report)."""
    return {str(m.id) for m in guild.members} if guild else set()
