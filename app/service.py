"""领域逻辑：登记、改缝一次、OCR 留存、坐标还原/归页/换算与现行两页装配。

核心坐标流水线（查询现行两页时）
================================
1. 所有 OCR 框先按其裁页版号的切页缝位与左右页偏移**还原到原图坐标**；
2. 再用**现行页缝**把还原后的框归到现行左页 / 现行右页；
3. 归页后换算成**现行页内像素坐标**（右页减去现行缝 x）；
4. 跨越现行缝的旧框无法可靠归页，进入 ``pending_reocr`` 单列待重识别；
5. 某页一旦收到现行缝（改缝后的复扫裁版）回传，整页以复扫结果替换
   （空文本 + 空框也算一次有效复扫）；
6. 只有左右两页都收到复扫，跨缝旧框队列才清空。

所有读取在单个 SQLite 快照事务内完成，保证一次查询只使用同一份已提交状态。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from fractions import Fraction
from typing import Any

from .db import Database
from .schemas import (
    CropVersionCreate,
    ImageCreate,
    OcrResultIn,
    PublishIn,
    RegionAcceptanceIn,
    SeamChangeIn,
)

LEFT, RIGHT = "left", "right"
SIDE_CN = {LEFT: "左页", RIGHT: "右页"}

VERDICT_CN = {
    "pass": "通过",
    "pending_rescan": "待复扫",
    "missing_scan": "漏扫",
}


class ApiError(Exception):
    """带 HTTP 状态码与业务错误码的领域异常。"""

    def __init__(self, status_code: int, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ---------------------------------------------------------------------------
# 序列化辅助
# ---------------------------------------------------------------------------

def image_dict(row: sqlite3.Row, change_count: int | None = None) -> dict[str, Any]:
    d = dict(row)
    if change_count is not None:
        d["seam_change_count"] = change_count
    d["seam_changed"] = bool(d.get("initial_seam_x") != d.get("seam_x"))
    return d


def _box_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "seq": row["seq"],
        "text": row["text"] or "",
        "x1": row["x1"],
        "y1": row["y1"],
        "x2": row["x2"],
        "y2": row["y2"],
    }


# ---------------------------------------------------------------------------
# 写入：登记原图 / 改缝 / 裁页版号 / OCR 回传
# ---------------------------------------------------------------------------

def register_image(db: Database, payload: ImageCreate) -> dict[str, Any]:
    if not (0 < payload.seam_x < payload.width):
        raise ApiError(
            422,
            "SEAM_OUT_OF_RANGE",
            f"初始页缝 seam_x 必须满足 0 < seam_x < width({payload.width})，收到 {payload.seam_x}",
        )
    ts = now_iso()
    with db.write_tx() as conn:
        exists = conn.execute(
            "SELECT image_id FROM images WHERE image_id = ?", (payload.image_id,)
        ).fetchone()
        if exists is not None:
            raise ApiError(409, "IMAGE_ALREADY_EXISTS", f"原图编号 {payload.image_id} 已登记")
        conn.execute(
            "INSERT INTO images(image_id, width, height, initial_seam_x, seam_x, title, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                payload.image_id,
                payload.width,
                payload.height,
                payload.seam_x,
                payload.seam_x,
                payload.title,
                ts,
                ts,
            ),
        )
        version = db.next_state_version(conn)
        row = conn.execute("SELECT * FROM images WHERE image_id = ?", (payload.image_id,)).fetchone()
    result = image_dict(row, change_count=0)
    result["state_version"] = version
    result["message"] = "原图尺寸与初始竖直页缝已登记"
    return result


def change_seam(db: Database, image_id: str, payload: SeamChangeIn) -> dict[str, Any]:
    with db.write_tx() as conn:
        img = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
        if img is None:
            raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {image_id}")
        if not (0 < payload.seam_x < img["width"]):
            raise ApiError(
                422,
                "SEAM_OUT_OF_RANGE",
                f"新页缝必须满足 0 < seam_x < width({img['width']})，收到 {payload.seam_x}",
            )
        prior = conn.execute(
            "SELECT image_id FROM seam_changes WHERE image_id = ?", (image_id,)
        ).fetchone()
        if prior is not None:
            raise ApiError(
                409,
                "SEAM_CHANGE_ALREADY_USED",
                f"原图 {image_id} 已经改过一次页缝（每张图仅可改缝一次），"
                f"现行缝位为 {img['seam_x']}",
            )
        if payload.seam_x == img["seam_x"]:
            raise ApiError(
                422,
                "SEAM_SAME_AS_CURRENT",
                f"新缝位 {payload.seam_x} 与现行缝位相同，无需改缝",
            )
        ts = now_iso()
        conn.execute(
            "INSERT INTO seam_changes(image_id, from_seam_x, to_seam_x, reason, changed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (image_id, img["seam_x"], payload.seam_x, payload.reason, ts),
        )
        conn.execute(
            "UPDATE images SET seam_x = ?, updated_at = ? WHERE image_id = ?",
            (payload.seam_x, ts, image_id),
        )
        version = db.next_state_version(conn)
        row = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
        change = conn.execute(
            "SELECT * FROM seam_changes WHERE image_id = ?", (image_id,)
        ).fetchone()
    return {
        "image": image_dict(row, change_count=1),
        "seam_change": dict(change),
        "state_version": version,
        "message": "页缝已修改（该图的一次改缝额度已用）",
    }


def register_crop_version(db: Database, payload: CropVersionCreate) -> dict[str, Any]:
    with db.write_tx() as conn:
        img = conn.execute("SELECT * FROM images WHERE image_id = ?", (payload.image_id,)).fetchone()
        if img is None:
            raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {payload.image_id}")
        if not (0 < payload.seam_x < img["width"]):
            raise ApiError(
                422,
                "SEAM_OUT_OF_RANGE",
                f"裁页缝位必须满足 0 < seam_x < width({img['width']})，收到 {payload.seam_x}",
            )
        existing = conn.execute(
            "SELECT * FROM crop_versions WHERE crop_version = ?", (payload.crop_version,)
        ).fetchone()
        created = True
        if existing is not None:
            if (
                existing["image_id"] != payload.image_id
                or int(existing["seam_x"]) != payload.seam_x
            ):
                raise ApiError(
                    409,
                    "CROP_VERSION_CONFLICT",
                    f"裁页版号 {payload.crop_version} 已登记到其他原图/缝位，"
                    f"不能重复登记为 {payload.image_id}@{payload.seam_x}",
                )
            created = False
            row = existing
        else:
            ts = now_iso()
            conn.execute(
                "INSERT INTO crop_versions(crop_version, image_id, seam_x, kind, label, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    payload.crop_version,
                    payload.image_id,
                    payload.seam_x,
                    payload.kind,
                    payload.label,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM crop_versions WHERE crop_version = ?", (payload.crop_version,)
            ).fetchone()
            db.next_state_version(conn)
    return {"crop_version": dict(row), "created": created}


def ingest_ocr(db: Database, payload: OcrResultIn) -> dict[str, Any]:
    """留存一次按 (裁页版号, 左右页) 的整页 OCR 回传。

    同一 ``(crop_version, side)`` 重复回传按整页替换（文字与框全部重建）。
    """
    boxes = [b.model_dump() for b in payload.boxes]
    ts = now_iso()
    with db.write_tx() as conn:
        cv = conn.execute(
            "SELECT * FROM crop_versions WHERE crop_version = ?", (payload.crop_version,)
        ).fetchone()

        if cv is None:
            # 允许 OCR 回调先于裁版登记到达：用回传内嵌几何补登裁页版号。
            if payload.image_id is None or payload.crop_seam_x is None:
                raise ApiError(
                    422,
                    "CROP_GEOMETRY_REQUIRED",
                    f"裁页版号 {payload.crop_version} 尚未登记；OCR 回传需附带 "
                    "image_id 与 crop_seam_x（该版切页所用竖直缝位），"
                    "以便把页内像素框还原到原图",
                )
            img = conn.execute(
                "SELECT * FROM images WHERE image_id = ?", (payload.image_id,)
            ).fetchone()
            if img is None:
                raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {payload.image_id}")
            if not (0 < payload.crop_seam_x < img["width"]):
                raise ApiError(
                    422,
                    "SEAM_OUT_OF_RANGE",
                    f"crop_seam_x 必须满足 0 < crop_seam_x < width({img['width']})",
                )
            conn.execute(
                "INSERT INTO crop_versions(crop_version, image_id, seam_x, kind, label, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    payload.crop_version,
                    payload.image_id,
                    payload.crop_seam_x,
                    payload.kind,
                    payload.label or "随OCR回传补登",
                    ts,
                ),
            )
            cv = conn.execute(
                "SELECT * FROM crop_versions WHERE crop_version = ?", (payload.crop_version,)
            ).fetchone()

        image_id = cv["image_id"]
        crop_seam = int(cv["seam_x"])
        img = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
        width, height = int(img["width"]), int(img["height"])

        # 校验页内框不越出该裁页的单页范围。
        crop_width = crop_seam if payload.side == LEFT else width - crop_seam
        for idx, b in enumerate(boxes):
            if b["x2"] > crop_width or b["y2"] > height:
                raise ApiError(
                    422,
                    "BOX_OUT_OF_CROP",
                    f"第 {idx} 个框超出 {payload.side} 页裁切范围 "
                    f"(页宽={crop_width}, 页高={height})：{b}",
                    details={"crop_width": crop_width, "crop_height": height, "box": b},
                )

        version = db.next_state_version(conn)
        existing_page = conn.execute(
            "SELECT id FROM ocr_pages WHERE crop_version = ? AND side = ?",
            (payload.crop_version, payload.side),
        ).fetchone()

        if existing_page is None:
            cur = conn.execute(
                "INSERT INTO ocr_pages(crop_version, side, text, received_at, state_version) "
                "VALUES (?, ?, ?, ?, ?)",
                (payload.crop_version, payload.side, payload.text, ts, version),
            )
            page_id = int(cur.lastrowid)
            replaced = False
        else:
            page_id = int(existing_page["id"])
            conn.execute(
                "UPDATE ocr_pages SET text = ?, received_at = ?, state_version = ? WHERE id = ?",
                (payload.text, ts, version, page_id),
            )
            conn.execute("DELETE FROM ocr_boxes WHERE ocr_page_id = ?", (page_id,))
            replaced = True

        for i, b in enumerate(boxes):
            seq = b["seq"] if b["seq"] is not None else i
            conn.execute(
                "INSERT INTO ocr_boxes(ocr_page_id, seq, text, x1, y1, x2, y2) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (page_id, seq, b["text"], b["x1"], b["y1"], b["x2"], b["y2"]),
            )

    return {
        "ocr_page_id": page_id,
        "image_id": image_id,
        "crop_version": payload.crop_version,
        "side": payload.side,
        "crop_seam_x": crop_seam,
        "text_length": len(payload.text),
        "box_count": len(boxes),
        "replaced_existing_page": replaced,
        "state_version": version,
        "received_at": ts,
        "message": "整页 OCR 结果已留存（SQLite 事务提交）",
    }


# ---------------------------------------------------------------------------
# 查询：列表 / 详情
# ---------------------------------------------------------------------------

def list_images(db: Database) -> dict[str, Any]:
    with db.read_tx() as conn:
        rows = conn.execute(
            "SELECT i.*, "
            "(SELECT COUNT(*) FROM seam_changes sc WHERE sc.image_id = i.image_id) AS seam_change_count "
            "FROM images i ORDER BY i.created_at, i.image_id"
        ).fetchall()
        items = []
        for r in rows:
            d = image_dict(r, change_count=int(r["seam_change_count"]))
            cov = conn.execute(
                "SELECT p.side AS side, COUNT(*) AS n FROM ocr_pages p "
                "JOIN crop_versions cv ON cv.crop_version = p.crop_version "
                "WHERE cv.image_id = ? AND cv.seam_x = ? GROUP BY p.side",
                (r["image_id"], int(r["seam_x"])),
            ).fetchall()
            d["current_frame_pages"] = {row["side"]: int(row["n"]) for row in cov}
            items.append(d)
        version = db.current_state_version(conn)
    return {"state_version": version, "count": len(items), "images": items}


def get_image_detail(db: Database, image_id: str) -> dict[str, Any]:
    with db.read_tx() as conn:
        img = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
        if img is None:
            raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {image_id}")
        changes = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM seam_changes WHERE image_id = ? ORDER BY changed_at", (image_id,)
            ).fetchall()
        ]
        crops = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM crop_versions WHERE image_id = ? ORDER BY created_at, crop_version",
                (image_id,),
            ).fetchall()
        ]
        pages = []
        page_rows = conn.execute(
            "SELECT p.*, cv.seam_x AS crop_seam_x, cv.kind AS crop_kind, cv.label AS crop_label "
            "FROM ocr_pages p JOIN crop_versions cv ON cv.crop_version = p.crop_version "
            "WHERE cv.image_id = ? ORDER BY p.id",
            (image_id,),
        ).fetchall()
        for p in page_rows:
            box_count = conn.execute(
                "SELECT COUNT(*) AS n FROM ocr_boxes WHERE ocr_page_id = ?", (p["id"],)
            ).fetchone()["n"]
            d = dict(p)
            d["box_count"] = int(box_count)
            pages.append(d)
        version = db.current_state_version(conn)
    return {
        "state_version": version,
        "image": image_dict(img, change_count=len(changes)),
        "seam_changes": changes,
        "crop_versions": crops,
        "ocr_pages": pages,
    }


def list_ocr_results(db: Database, image_id: str | None = None, crop_version: str | None = None) -> dict[str, Any]:
    sql = (
        "SELECT p.id, p.crop_version, p.side, p.text, p.received_at, p.state_version, "
        "cv.image_id, cv.seam_x AS crop_seam_x, cv.kind AS crop_kind "
        "FROM ocr_pages p JOIN crop_versions cv ON cv.crop_version = p.crop_version WHERE 1=1"
    )
    params: list[Any] = []
    if image_id:
        sql += " AND cv.image_id = ?"
        params.append(image_id)
    if crop_version:
        sql += " AND p.crop_version = ?"
        params.append(crop_version)
    sql += " ORDER BY p.id"
    with db.read_tx() as conn:
        rows = conn.execute(sql, params).fetchall()
        pages = []
        for r in rows:
            d = dict(r)
            d["boxes"] = [
                _box_row_to_dict(b)
                for b in conn.execute(
                    "SELECT * FROM ocr_boxes WHERE ocr_page_id = ? ORDER BY seq, id", (r["id"],)
                ).fetchall()
            ]
            pages.append(d)
        version = db.current_state_version(conn)
    return {"state_version": version, "count": len(pages), "ocr_pages": pages}


# ---------------------------------------------------------------------------
# 坐标流水线与现行两页视图
# ---------------------------------------------------------------------------

def restore_to_original(box: dict[str, Any], page_row: sqlite3.Row | dict[str, Any]) -> dict[str, int]:
    """把页内框还原到原图坐标。

    左页裁切原点为原图 ``(0, 0)``；右页裁切原点为 ``(crop_seam_x, 0)``
    （竖直缝切页，纵向不偏移）。
    """
    side = page_row["side"]
    crop_seam = int(page_row["crop_seam_x"])
    offset_x = 0 if side == LEFT else crop_seam
    return {
        "x1": int(box["x1"]) + offset_x,
        "y1": int(box["y1"]),
        "x2": int(box["x2"]) + offset_x,
        "y2": int(box["y2"]),
    }


def assign_and_convert(restored: dict[str, int], seam_x: int) -> tuple[str, dict[str, int] | None]:
    """按现行页缝归页并换算为现行页内坐标。

    返回 ``(bucket, current_page_box)``；bucket 为 ``left`` / ``right`` / ``cross``。
    边界约定：框右边恰好落在缝上归左页，框左边恰好落在缝上归右页；
    只有严格跨越 ``x1 < seam < x2`` 才判为跨缝。
    """
    x1, y1, x2, y2 = restored["x1"], restored["y1"], restored["x2"], restored["y2"]
    if x1 < seam_x < x2:
        return "cross", None
    if x2 <= seam_x:
        return LEFT, {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
    return RIGHT, {"x1": x1 - seam_x, "y1": y1, "x2": x2 - seam_x, "y2": y2}


def reading_order(boxes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按阅读顺序（先按行聚类、行内按 x）排序原始框字典。"""
    return _reading_order(boxes, lambda b: b)


def _reading_order(items: list[Any], coord) -> list[Any]:
    """通用阅读顺序排序；``coord(item)`` 返回含 x1/y1/x2/y2 的坐标字典。"""
    if not items:
        return []
    ordered = sorted(items, key=lambda b: (int(coord(b)["y1"]), int(coord(b)["x1"])))
    lines: list[dict[str, Any]] = []
    for item in ordered:
        c = coord(item)
        cy = (int(c["y1"]) + int(c["y2"])) / 2.0
        h = max(1, int(c["y2"]) - int(c["y1"]))
        for line in lines:
            if abs(cy - line["cy"]) <= max(6.0, line["height"] * 0.5):
                line["items"].append(item)
                line["cy"] = (line["cy"] * (len(line["items"]) - 1) + cy) / len(line["items"])
                line["height"] = max(line["height"], h)
                break
        else:
            lines.append({"cy": cy, "height": h, "items": [item]})
    result: list[Any] = []
    for line in sorted(lines, key=lambda L: L["cy"]):
        result.extend(sorted(line["items"], key=lambda b: int(coord(b)["x1"])))
    return result


def _served_box(
    box: dict[str, Any],
    current_box: dict[str, int],
    restored: dict[str, int],
    row: dict[str, Any] | sqlite3.Row,
    origin: str,
    seq: int,
) -> dict[str, Any]:
    return {
        "seq": seq,
        "text": box.get("text") or "",
        "x1": current_box["x1"],
        "y1": current_box["y1"],
        "x2": current_box["x2"],
        "y2": current_box["y2"],
        "frame": "current_page_local",
        "restored_original_box": restored,
        "provenance": {
            "origin": origin,  # rescan_callback / initial_ocr
            "crop_version": row["crop_version"],
            "source_side": row["side"],
            "crop_seam_x": int(row["crop_seam_x"]),
            "ocr_page_id": row["id"],
            "source_seq": box.get("seq"),
        },
    }


def _load_snapshot(conn: sqlite3.Connection, image_id: str) -> dict[str, Any]:
    img = conn.execute("SELECT * FROM images WHERE image_id = ?", (image_id,)).fetchone()
    if img is None:
        raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {image_id}")
    change = conn.execute(
        "SELECT * FROM seam_changes WHERE image_id = ?", (image_id,)
    ).fetchone()
    page_rows = conn.execute(
        "SELECT p.id, p.crop_version, p.side, p.text, p.received_at, p.state_version, "
        "cv.seam_x AS crop_seam_x, cv.kind AS crop_kind, cv.label AS crop_label "
        "FROM ocr_pages p JOIN crop_versions cv ON cv.crop_version = p.crop_version "
        "WHERE cv.image_id = ? ORDER BY p.id",
        (image_id,),
    ).fetchall()
    pages: list[dict[str, Any]] = []
    for p in page_rows:
        d = dict(p)
        d["boxes"] = [
            dict(b)
            for b in conn.execute(
                "SELECT seq, text, x1, y1, x2, y2 FROM ocr_boxes "
                "WHERE ocr_page_id = ? ORDER BY seq, id", (p["id"],)
            ).fetchall()
        ]
        pages.append(d)
    version = db_current_version(conn)
    return {"image": dict(img), "change": dict(change) if change else None,
            "pages": pages, "state_version": version}


def db_current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT CAST(value AS INTEGER) AS v FROM meta WHERE key = 'state_version'"
    ).fetchone()
    return int(row["v"]) if row else 0


def build_current_view(snap: dict[str, Any]) -> dict[str, Any]:
    """纯函数：由一份已提交快照装配现行两页视图。"""
    img = snap["image"]
    width, height = int(img["width"]), int(img["height"])
    seam = int(img["seam_x"])
    initial_seam = int(img["initial_seam_x"])
    seam_changed = snap["change"] is not None
    pages = snap["pages"]

    # 现行缝位同帧的回传行：按提交状态版本/行 id 取每页最新一条。
    current_frame: dict[str, dict[str, Any]] = {}
    for r in sorted(pages, key=lambda r: (int(r["state_version"]), int(r["id"]))):
        if int(r["crop_seam_x"]) == seam:
            current_frame[r["side"]] = r

    rescan_coverage = {s: (seam_changed and s in current_frame) for s in (LEFT, RIGHT)}
    current_coverage = {s: s in current_frame for s in (LEFT, RIGHT)}
    both_rescanned = rescan_coverage[LEFT] and rescan_coverage[RIGHT]

    assigned: dict[str, list[dict[str, Any]]] = {LEFT: [], RIGHT: []}
    pending: list[dict[str, Any]] = []
    cross_all: list[dict[str, Any]] = []

    # 旧世代（裁页缝 != 现行缝）的框：还原 -> 归页 -> 换算。
    legacy_rows = [r for r in pages if int(r["crop_seam_x"]) != seam]
    for row in legacy_rows:
        for box in row["boxes"]:
            restored = restore_to_original(box, row)
            bucket, cur_box = assign_and_convert(restored, seam)
            if bucket == "cross":
                item = {
                    "reason": "box_crosses_current_seam",
                    "current_seam_x": seam,
                    "text": box.get("text") or "",
                    "restored_original_box": restored,
                    "source_page_local_box": {
                        "x1": int(box["x1"]), "y1": int(box["y1"]),
                        "x2": int(box["x2"]), "y2": int(box["y2"]),
                    },
                    "source": {
                        "crop_version": row["crop_version"],
                        "source_side": row["side"],
                        "crop_seam_x": int(row["crop_seam_x"]),
                        "crop_kind": row.get("crop_kind"),
                        "ocr_page_id": row["id"],
                        "received_at": row["received_at"],
                    },
                }
                pending.append(item)
                cross_all.append(item)
            else:
                assigned[bucket].append(
                    {
                        "_box": box,
                        "_current": cur_box,
                        "_restored": restored,
                        "_row": row,
                        "_origin": "initial_ocr",
                    }
                )

    pending.sort(key=lambda it: (it["restored_original_box"]["x1"],
                                 it["restored_original_box"]["y1"]))
    cross_all.sort(key=lambda it: (it["restored_original_box"]["x1"],
                                   it["restored_original_box"]["y1"]))

    def _materialize_pool(side: str) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
        items = _reading_order(assigned[side], lambda it: it["_current"])
        out_boxes, contributors, legacy_texts = [], set(), []
        for seq, it in enumerate(items):
            out_boxes.append(
                _served_box(it["_box"], it["_current"], it["_restored"],
                            it["_row"], it["_origin"], seq)
            )
            contributors.add(it["_row"]["crop_version"])
            lt = {"crop_version": it["_row"]["crop_version"],
                  "side": it["_row"]["side"], "text": it["_row"]["text"]}
            if lt not in legacy_texts:
                legacy_texts.append(lt)
        return out_boxes, sorted(contributors), legacy_texts

    def _authoritative_view(side: str, row: dict[str, Any], is_rescan: bool) -> dict[str, Any]:
        # 复扫/登记缝整页结果同样走一遍统一变换（同缝时坐标恒等），保证口径一致。
        raw = reading_order(row["boxes"])
        out_boxes = []
        for seq, box in enumerate(raw):
            restored = restore_to_original(box, row)
            bucket, cur = assign_and_convert(restored, seam)
            if bucket == "cross" or cur is None:
                # 按裁页范围校验后不可能发生；防御性地不放进页面框。
                continue
            out_boxes.append(
                _served_box(box, cur, restored, row,
                            "rescan_callback" if is_rescan else "initial_ocr", seq)
            )
        is_empty = (row["text"].strip() == "" and len(row["boxes"]) == 0)
        if is_rescan:
            status = "rescanned_empty" if is_empty else "rescanned"
            served_by = "rescan_callback_whole_page_replacement"
        else:
            status = "initial_empty" if is_empty else "initial_registered"
            served_by = "initial_callback_as_registered"
        return {
            "side": side,
            "side_cn": SIDE_CN[side],
            "served_by": served_by,
            "status": status,
            "whole_page_replaced": bool(is_rescan),
            "rescan_received": bool(is_rescan),
            "crop_version": row["crop_version"],
            "crop_seam_x": int(row["crop_seam_x"]),
            "received_at": row["received_at"],
            "state_version": int(row["state_version"]),
            "text": row["text"],
            "box_count": len(out_boxes),
            "boxes": out_boxes,
        }

    pages_view: dict[str, Any] = {}
    for side in (LEFT, RIGHT):
        auth = current_frame.get(side)
        if auth is not None and seam_changed:
            # 改缝后，现行缝同帧回传 = 复扫结果，整页替换（空结果也算）。
            pages_view[side] = _authoritative_view(side, auth, is_rescan=True)
        elif auth is not None and not seam_changed:
            # 未改缝：现行缝就是登记缝，初次 OCR 整页原样沿用。
            pages_view[side] = _authoritative_view(side, auth, is_rescan=False)
        else:
            out_boxes, contributors, legacy_texts = _materialize_pool(side)
            assembled = "\n".join(b["text"] for b in out_boxes if b["text"])
            if out_boxes:
                status = "initial_remapped"
                served_by = "remapped_initial_boxes"
            else:
                status = "no_available_boxes"
                served_by = "none"
            pages_view[side] = {
                "side": side,
                "side_cn": SIDE_CN[side],
                "served_by": served_by,
                "status": status,
                "whole_page_replaced": False,
                "rescan_received": False,
                "crop_version": None,
                "contributing_crop_versions": contributors,
                "legacy_full_texts": legacy_texts,
                "text": assembled,
                "box_count": len(out_boxes),
                "boxes": out_boxes,
            }

    # 待重识别队列的开闭：改缝场景下以两页复扫到齐为准。
    if seam_changed:
        if both_rescanned:
            reocr_status = "resolved"
            active_pending: list[dict[str, Any]] = []
            message = "左右两页均已收到复扫结果，现行两页已按复扫整页替换；跨缝旧框不再单列待识别。"
        else:
            reocr_status = "waiting_for_rescan"
            active_pending = pending
            missing = [SIDE_CN[s] for s in (LEFT, RIGHT) if not rescan_coverage[s]]
            message = (
                f"存在跨越现行页缝的初次识别旧框，已单列待重识别；"
                f"尚缺 {'、'.join(missing)} 的复扫结果，两页复扫到齐后队列清空。"
            )
    elif pending:
        reocr_status = "waiting_for_rescan"
        active_pending = pending
        message = "存在与现行缝不一致的旧裁版框跨缝，需复扫后归页。"
    else:
        reocr_status = "not_required"
        active_pending = []
        message = "该图未改缝，现行页缝与登记缝一致，无跨缝待重识别框。"

    return {
        "image_id": img["image_id"],
        "state_version": snap["state_version"],
        "snapshot_at": now_iso(),
        "image": {
            "image_id": img["image_id"],
            "title": img["title"],
            "width": width,
            "height": height,
            "initial_seam_x": initial_seam,
            "seam_x": seam,
            "seam_changed": seam_changed,
            "seam_change": snap["change"],
            "created_at": img["created_at"],
            "updated_at": img["updated_at"],
        },
        "coordinate_frames": {
            "original": "原图坐标：原点左上角，x 向右、y 向下，单位像素",
            "current_left": f"现行左页页内坐标 = 原图坐标（x ∈ [0, {seam}]）",
            "current_right": f"现行右页页内坐标：x_page = x_original - {seam}（原图 x ∈ [{seam}, {width}]）",
            "seam_x": seam,
        },
        "pages": pages_view,
        "rescan_coverage": {
            "left": rescan_coverage[LEFT],
            "right": rescan_coverage[RIGHT],
            "both": both_rescanned,
            "missing_sides": [s for s in (LEFT, RIGHT) if not rescan_coverage[s]],
        },
        "pending_reocr": active_pending,
        "cross_seam_old_box_count": len(cross_all),
        "cross_seam_boxes_all": cross_all,
        "reocr_status": reocr_status,
        "message": message,
    }


def get_current_pages(db: Database, image_id: str) -> dict[str, Any]:
    """查询现行两页：单个只读快照事务 + 纯函数装配。"""
    with db.read_tx() as conn:
        snap = _load_snapshot(conn, image_id)
        view = build_current_view(snap)
    return view


def get_pending_reocr(db: Database, image_id: str) -> dict[str, Any]:
    view = get_current_pages(db, image_id)
    return {
        "image_id": image_id,
        "state_version": view["state_version"],
        "reocr_status": view["reocr_status"],
        "rescan_coverage": view["rescan_coverage"],
        "pending_reocr": view["pending_reocr"],
        "cross_seam_boxes_all": view["cross_seam_boxes_all"],
        "message": view["message"],
    }


# ---------------------------------------------------------------------------
# 按图验收：原图印刷区覆盖下界/上界与判定
# ---------------------------------------------------------------------------

def _has_text(box: dict[str, Any]) -> bool:
    """“有字框”：框内识别出非空文字。"""
    return bool((box.get("text") or "").strip())


def _clip_rect(
    rect: dict[str, int], region: dict[str, int]
) -> tuple[int, int, int, int] | None:
    """把矩形裁剪到验收区内；无交集返回 None。"""
    x1 = max(int(rect["x1"]), int(region["x1"]))
    y1 = max(int(rect["y1"]), int(region["y1"]))
    x2 = min(int(rect["x2"]), int(region["x2"]))
    y2 = min(int(rect["y2"]), int(region["y2"]))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def _union_area(rects: list[dict[str, int]], region: dict[str, int]) -> int:
    """矩形落在验收区内的**并集**面积（原图坐标；重叠只计一次）。"""
    clipped = [c for c in (_clip_rect(r, region) for r in rects) if c is not None]
    if not clipped:
        return 0
    xs = sorted({r[0] for r in clipped} | {r[2] for r in clipped})
    area = 0
    prev = xs[0]
    active: list[tuple[int, int]] = []
    for x in xs:
        if active:
            # 求当前活动区间在 y 方向的并集长度。
            ys = sorted((r[1], r[3]) for r in active)
            total_y = 0
            cur_lo, cur_hi = ys[0]
            for lo, hi in ys[1:]:
                if lo > cur_hi:
                    total_y += cur_hi - cur_lo
                    cur_lo, cur_hi = lo, hi
                else:
                    cur_hi = max(cur_hi, lo, hi)
            total_y += cur_hi - cur_lo
            area += total_y * (x - prev)
        # [prev, x) 段结束后，先移除在 x 处结束的矩形，再加入从 x 开始的矩形。
        active = [r for r in active if r[2] != x]
        active.extend(r for r in clipped if r[0] == x)
        prev = x
    return area


def _collect_lower_boxes(view: dict[str, Any]) -> list[dict[str, int]]:
    """现行两页的有字框（已还原到原图坐标）。"""
    out: list[dict[str, int]] = []
    for side in (LEFT, RIGHT):
        page = view["pages"][side]
        for box in page["boxes"]:
            if _has_text(box):
                out.append(box["restored_original_box"])
    return out


def _collect_pending_boxes(view: dict[str, Any]) -> list[dict[str, int]]:
    """待重识别的有字框（活动队列；已 resolved 时为空）。"""
    return [
        item["restored_original_box"]
        for item in view["pending_reocr"]
        if _has_text(item)
    ]


def _validate_regions(image: dict[str, Any], regions: list[Any]) -> list[dict[str, Any]]:
    """校验验收区：编号唯一、矩形落在原图内。"""
    width, height = int(image["width"]), int(image["height"])
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for r in regions:
        if r.region_id in seen:
            raise ApiError(
                422,
                "REGION_DUPLICATE_ID",
                f"验收区编号 {r.region_id} 在同一请求中重复",
            )
        seen.add(r.region_id)
        if r.x2 > width or r.y2 > height:
            raise ApiError(
                422,
                "REGION_OUT_OF_IMAGE",
                f"验收区 {r.region_id} 超出原图范围（{width}×{height}）："
                f"({r.x1},{r.y1})-({r.x2},{r.y2})",
                details={"width": width, "height": height},
            )
        out.append(
            {
                "region_id": r.region_id,
                "x1": r.x1,
                "y1": r.y1,
                "x2": r.x2,
                "y2": r.y2,
                "min_coverage": float(r.min_coverage),
            }
        )
    return out


def _region_acceptance(view: dict[str, Any], regions: list[dict[str, Any]]) -> dict[str, Any]:
    """纯函数：由现行两页视图 + 验收区计算上下界与判定。"""
    lower_boxes = _collect_lower_boxes(view)
    pending_boxes = _collect_pending_boxes(view)
    results: list[dict[str, Any]] = []
    for region in regions:
        area = (region["x2"] - region["x1"]) * (region["y2"] - region["y1"])
        lower_area = _union_area(lower_boxes, region)
        # 上界 = 现行两页有字框 ∪ 待重识别有字框（重叠仍只计一次）。
        upper_area = _union_area(lower_boxes + pending_boxes, region)
        lower_cov = lower_area / area
        upper_cov = upper_area / area
        # 用有理数比较，避免浮点边界误判（如 0.7×100）。
        required = Fraction(str(region["min_coverage"])) * area
        if lower_area >= required:
            verdict = "pass"
        elif upper_area < required:
            verdict = "missing_scan"
        else:
            verdict = "pending_rescan"
        results.append(
            {
                **region,
                "region_area": area,
                "lower_area": lower_area,
                "upper_area": upper_area,
                "lower_coverage": round(lower_cov, 6),
                "upper_coverage": round(upper_cov, 6),
                "verdict": verdict,
                "verdict_cn": VERDICT_CN[verdict],
            }
        )

    if all(r["verdict"] == "pass" for r in results):
        overall = "pass"
    elif any(r["verdict"] == "missing_scan" for r in results):
        overall = "missing_scan"
    else:
        overall = "pending_rescan"

    return {
        "regions": results,
        "overall_verdict": overall,
        "overall_verdict_cn": VERDICT_CN[overall],
        "all_passed": overall == "pass",
        "counts": {
            "pass": sum(1 for r in results if r["verdict"] == "pass"),
            "pending_rescan": sum(1 for r in results if r["verdict"] == "pending_rescan"),
            "missing_scan": sum(1 for r in results if r["verdict"] == "missing_scan"),
        },
    }


def _acceptance_fingerprint(
    view: dict[str, Any], regions: list[dict[str, Any]], acceptance: dict[str, Any]
) -> str:
    """验收数据指纹：只看本图现行 OCR 内容、验收区与逐区结果，不看时间戳。

    发布时在写事务内重算并比对；内容一变（复扫替换、旧结果重传等）指纹即变，
    从而保证“验收所用的 OCR 数据仍是现行结果”。
    """
    img = view["image"]
    pages = {}
    for side in (LEFT, RIGHT):
        page = view["pages"][side]
        pages[side] = {
            "status": page["status"],
            "crop_version": page.get("crop_version"),
            "text": page["text"],
            "boxes": [
                {
                    "text": b["text"],
                    "x1": b["x1"], "y1": b["y1"], "x2": b["x2"], "y2": b["y2"],
                    "restored_original_box": b["restored_original_box"],
                    "origin": b["provenance"]["origin"],
                    "source_crop_version": b["provenance"]["crop_version"],
                    "source_side": b["provenance"]["source_side"],
                    "crop_seam_x": b["provenance"]["crop_seam_x"],
                }
                for b in page["boxes"]
            ],
        }
    payload = {
        "image": {
            "image_id": img["image_id"],
            "width": img["width"],
            "height": img["height"],
            "initial_seam_x": img["initial_seam_x"],
            "seam_x": img["seam_x"],
        },
        "pages": pages,
        "pending_reocr": [
            {
                "text": item["text"],
                "restored_original_box": item["restored_original_box"],
                "source": item["source"],
            }
            for item in view["pending_reocr"]
        ],
        "regions": regions,
        "acceptance": {
            "regions": [
                {
                    "region_id": r["region_id"],
                    "region_area": r["region_area"],
                    "lower_area": r["lower_area"],
                    "upper_area": r["upper_area"],
                    "verdict": r["verdict"],
                }
                for r in acceptance["regions"]
            ],
            "overall_verdict": acceptance["overall_verdict"],
        },
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def get_region_acceptance(
    db: Database, image_id: str, payload: RegionAcceptanceIn
) -> dict[str, Any]:
    """按图验收（只读）：现行两页有字框算下界，计入待重识别有字框算上界。"""
    with db.read_tx() as conn:
        snap = _load_snapshot(conn, image_id)
        view = build_current_view(snap)
        regions = _validate_regions(view["image"], payload.regions)
        acceptance = _region_acceptance(view, regions)
        fingerprint = _acceptance_fingerprint(view, regions, acceptance)
    return {
        "image_id": image_id,
        "state_version": view["state_version"],
        "image": view["image"],
        "rescan_coverage": view["rescan_coverage"],
        "reocr_status": view["reocr_status"],
        "regions": acceptance["regions"],
        "overall_verdict": acceptance["overall_verdict"],
        "overall_verdict_cn": acceptance["overall_verdict_cn"],
        "all_passed": acceptance["all_passed"],
        "counts": acceptance["counts"],
        "acceptance_fingerprint": fingerprint,
        "message": (
            "全部验收区下界达标，可发布。"
            if acceptance["all_passed"]
            else "存在未达标验收区，暂不可发布；已发布结果不受影响。"
        ),
    }


# ---------------------------------------------------------------------------
# 发布：全部区通过 + 验收数据仍为现行结果
# ---------------------------------------------------------------------------

def publish(
    db: Database, image_id: str, payload: PublishIn
) -> dict[str, Any]:
    """发布现行两页与验收结果。

    在**同一个写事务**内重算验收并核对指纹：
    * 指纹缺失 / 与重算不一致 → 409，说明验收后 OCR 数据已变，需重新验收；
    * 任一验收区未通过 → 409，不写入任何内容；
    * 只有全部通过且数据仍是现行结果，才把两页快照 + 验收结果一并落库。
    写入失败整体回滚，``GET published-pages`` 继续返回上一次成功发布的结果。
    """
    ts = now_iso()
    with db.write_tx() as conn:
        snap = _load_snapshot(conn, image_id)
        view = build_current_view(snap)
        regions = _validate_regions(view["image"], payload.regions)
        acceptance = _region_acceptance(view, regions)
        fingerprint = _acceptance_fingerprint(view, regions, acceptance)

        if payload.acceptance_fingerprint is None:
            raise ApiError(
                422,
                "PUBLISH_FINGERPRINT_REQUIRED",
                "发布需附带验收响应中的 acceptance_fingerprint，"
                "用于确认验收所用的 OCR 数据仍是现行结果",
            )
        if payload.acceptance_fingerprint != fingerprint:
            raise ApiError(
                409,
                "ACCEPTANCE_STALE",
                "验收后本图 OCR 数据已变化（或验收区/最低覆盖率不一致），"
                "验收指纹不再匹配现行结果；请重新验收后再发布。",
                details={
                    "expected": fingerprint,
                    "provided": payload.acceptance_fingerprint,
                    "state_version": view["state_version"],
                },
            )
        if not acceptance["all_passed"]:
            raise ApiError(
                409,
                "ACCEPTANCE_NOT_PASSED",
                "存在未通过验收的印刷区，不能发布；全文库仍可查询上次发布结果。",
                details={"regions": acceptance["regions"], "counts": acceptance["counts"]},
            )

        acceptance_state_version = view["state_version"]
        cur = conn.execute(
            "INSERT INTO publications(image_id, acceptance_state_version, "
            "acceptance_fingerprint, overall_verdict, published_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (image_id, acceptance_state_version, fingerprint,
             acceptance["overall_verdict"], ts),
        )
        publication_id = int(cur.lastrowid)
        for r in acceptance["regions"]:
            conn.execute(
                "INSERT INTO publication_regions(publication_id, region_id, x1, y1, x2, y2, "
                "min_coverage, region_area, lower_area, lower_coverage, upper_area, "
                "upper_coverage, verdict) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (publication_id, r["region_id"], r["x1"], r["y1"], r["x2"], r["y2"],
                 r["min_coverage"], r["region_area"], r["lower_area"], r["lower_coverage"],
                 r["upper_area"], r["upper_coverage"], r["verdict"]),
            )
        for side in (LEFT, RIGHT):
            page = dict(view["pages"][side])
            conn.execute(
                "INSERT INTO publication_pages(publication_id, side, page_json) VALUES (?, ?, ?)",
                (publication_id, side,
                 json.dumps(page, ensure_ascii=False, sort_keys=True)),
            )
        version = db.next_state_version(conn)
        conn.execute(
            "UPDATE publications SET published_state_version = ? WHERE id = ?",
            (version, publication_id),
        )

    return {
        "image_id": image_id,
        "publication_id": publication_id,
        "acceptance_state_version": acceptance_state_version,
        "state_version": version,
        "published_at": ts,
        "acceptance_fingerprint": fingerprint,
        "regions": acceptance["regions"],
        "overall_verdict": acceptance["overall_verdict"],
        "counts": acceptance["counts"],
        "pages": {side: view["pages"][side] for side in (LEFT, RIGHT)},
        "message": "全部验收区通过且验收数据仍为现行结果，两页与验收结果已一并发布。",
    }


def get_published_pages(db: Database, image_id: str) -> dict[str, Any]:
    """全文库按图查询上次成功发布的全部结果（只读）。"""
    with db.read_tx() as conn:
        img = conn.execute("SELECT image_id FROM images WHERE image_id = ?", (image_id,)).fetchone()
        if img is None:
            raise ApiError(404, "IMAGE_NOT_FOUND", f"未找到原图 {image_id}")
        pub = conn.execute(
            "SELECT * FROM publications WHERE image_id = ? ORDER BY id DESC LIMIT 1",
            (image_id,),
        ).fetchone()
        if pub is None:
            raise ApiError(
                404,
                "PUBLICATION_NOT_FOUND",
                f"原图 {image_id} 尚无成功发布结果",
                details={"image_id": image_id},
            )
        pub_regions = conn.execute(
            "SELECT region_id, x1, y1, x2, y2, min_coverage, region_area, lower_area, "
            "lower_coverage, upper_area, upper_coverage, verdict "
            "FROM publication_regions WHERE publication_id = ? ORDER BY id",
            (pub["id"],),
        ).fetchall()
        pages = {}
        for row in conn.execute(
            "SELECT side, page_json FROM publication_pages WHERE publication_id = ?",
            (pub["id"],),
        ).fetchall():
            pages[row["side"]] = json.loads(row["page_json"])
        version = db.current_state_version(conn)
    regions = []
    for r in pub_regions:
        d = dict(r)
        d["verdict_cn"] = VERDICT_CN.get(d["verdict"], d["verdict"])
        regions.append(d)
    return {
        "image_id": image_id,
        "state_version": version,
        "publication": {
            "publication_id": pub["id"],
            "image_id": pub["image_id"],
            "acceptance_state_version": pub["acceptance_state_version"],
            "published_state_version": pub["published_state_version"],
            "acceptance_fingerprint": pub["acceptance_fingerprint"],
            "overall_verdict": pub["overall_verdict"],
            "published_at": pub["published_at"],
            "regions": regions,
            "pages": {"left": pages.get(LEFT), "right": pages.get(RIGHT)},
        },
        "message": "返回该图上一次成功发布的全部结果（验收未过或写入失败不影响此结果）。",
    }
