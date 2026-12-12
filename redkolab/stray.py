# SPDX-License-Identifier: GPL-3.0-or-later
"""红红子lab 场景维护：扫描并清理游离体块（2.25.0）+ 应用宿主布尔并删除刀具（2.26.0）
+ 无效刀具的无影响证明并入同一个「扫描并清理游离体块」（2.27.0）

一个**独立模块**：面板「场景维护」放两个并列按钮
「扫描并清理游离体块」与「应用宿主布尔并删除刀具」；点前一个 →
扫描 → 分析 → 结果预览弹窗 → 用户**明确确认**之后才执行安全清理。
默认只扫描，不碰场景。

2.27.0 把「清理无效刀具（远离宿主 / 未作用在表面）」**合进第一个按钮**（面板仍然
只有两个按钮，不新增第三个）：扫描阶段除了原有的 A 档游离体块，还会对**全部 B 档**
（被布尔引用的刀具）逐个（刀具, 宿主）做**无影响证明**，见下文「无影响证明」。

2.26.0 再加的第二个按钮（**A 档清理那条流程一个字没改**）：

* 预览里**逐行勾选**（``CollectionProperty`` + ``HHZ_PG_stray_pick``），
  只有 **B 档**（被布尔引用的刀具）给勾选框，C / D / E / U 只显示原因；
* 对每个勾选的刀具：**先应用它宿主的布尔修改器，再删这颗刀具**，
  执行前**重新扫一遍引用表**（场景可能已变）；
* 宿主网格数据多用户 / 主机不是网格 / 带形态键 → **跳过该宿主并记录原因**，
  **绝不 Make Local / 单用户化**；只要有任何一个宿主没应用成功，
  **这颗刀具一律保留**（绝不留下「刀具删了、布尔没烘焙」的断引用）；
* 宿主所在集合被集合实例引用 → **照常处理**（用户明确选了 C 版），
  但在确认框里**红色点名警告**、报告里**单独列出宿主与受影响的实例集合**；
* 执行前**先备份**（复用 :func:`backup_current_file`，失败即中止），算符带 ``UNDO``。

报告从 2.26.0 起落在 ``<.blend 目录>/redkolab_reports/``（不再堆在 .blend 同目录），
自动轮转只留最近 :data:`REPORT_KEEP_LIMIT` 份，并覆盖一份固定名 ``latest.txt``。

纯本地实现，不联网：本插件原本就没有任何 DeepSeek / API / 网络客户端
（全文只有一个 ``"api_key"`` 字符串，那是迁移包的凭据黑名单），
所以 API 不可用时这个功能照样完整工作。

## 为什么不用「坐标 > 1000 就算异常」

场景里的坐标绝对值没有意义：一个 301 MB 的班级场景里，正常资产铺满几千单位很常见。
判据全部换成**局部相对量**：

1. 以「所属集合 / 实例分支」为基准做局部空间聚类；
2. 包围盒中心 + 尺寸，用**距离中位数**与 **MAD**（中位数绝对偏差）找异常值，
   阈值 = ``max(中位数 + 3.5 x MAD, 中位数 x 4, 局部对象尺寸中位数 x 3)``；
3. 集合实例**逐实例展开**（``acc = 实例空物体的 matrix_world``，
   嵌套时 ``acc = 父实例 acc x 子空物体 matrix_world``），
   成员位置 = ``acc`` 作用在该物体 ``matrix_world`` 包围盒中心上，
   **不同实例绝不合并判断**；内部集合引用循环有 visited 集合 + 深度上限。

## 布尔引用安全（最重要）

删除前遍历**所有**物体的 Boolean Modifier，同时查
``operand_type == 'OBJECT'`` 的 ``mod.object`` 与 ``'COLLECTION'`` 的
``mod.collection.objects``，一次遍历建成 ``{被引用体: [宿主, ...]}``（O(N+M)）。

判定分五档（见 :func:`classify_status`）：

* **A 可清理**：隐藏 + 明显偏离所属主体 + 无布尔引用 + 无子级 + 无其它依赖；
* **B 布尔引用保护**：被一个或多个布尔修改器引用 → 禁止自动删除；
* **C 需人工检查**：有父子关系 / 集合实例依赖 / 共享依赖 / 归属不确定；
* **D 只报告**：原本就指向空对象的布尔修改器（切割体早已缺失）；
* **E 保留**：巨型线框板与正常组外资产，不能因为尺寸大或坐标远就删。

**任何情况下都不会通过删刀具间接破坏正常模型的布尔效果。**

## 无影响证明（2.27.0，安全基石）

一颗被布尔引用的刀具，如果它**对宿主的布尔结果没有任何影响**，那么删掉它，
宿主的网格**一个顶点都不会变** —— 所以**不需要应用（烘焙）布尔**，
也没有形状变化风险。「没有影响」必须被**证明**，不能靠猜：

1. **几何预筛**（快，只用来提前给出可读原因）：刀具世界 AABB 与宿主世界 AABB
   **不相交** -> ``far``；相交但刀具**完全包住宿主** -> ``encloses``（危险：
   difference 会把宿主整个吃掉，一律不清理，只报告）；其它 -> 正常进入下一步。
2. **精确证明**（必须做）：把宿主上**引用这颗刀具的全部布尔修改器**的
   ``show_viewport`` 逐个置 False -> ``depsgraph.update()`` -> 取宿主**求值网格**
   顶点快照 -> 恢复 True -> 再取一次 -> **顶点数 + 排序后逐项坐标（容差 1e-6）
   + 面数**全部相同才算这一对「无影响」。
3. 一颗刀具可能有**多个宿主**（含集合型布尔）：**全部**宿主都无影响才算候选；
   任何一台有影响 / 危险 / 未证明，这颗刀具整体不清理。
4. 无论成败都用 ``try/finally`` 把 ``show_viewport`` 恢复原值，并在最后**逐个断言**
   已经还原（不还原就是改坏用户的场景）。
5. 类别：``far``（无影响且 AABB 不相交）/ ``no_effect``（无影响但 AABB 相交，
   例如刀具在宿主的内部空腔里）/ ``affects``（有影响，不清理）/ ``encloses``
   （危险，不清理）/ ``unknown``（证明过程出错或没证明完，不清理）。
6. 证明为 ``far`` / ``no_effect`` 的刀具**并入同一次「执行安全清理」的候选清单**，
   与 A 档游离体块一起在预览的同一张表里出现；A 档判据与 2.25.0 一个字没改。
7. 执行阶段会**重新证明一次**（预览可能开着很久，场景可能已变），删除前后还会
   对受影响宿主的求值网格**再比一次顶点快照**，结果写进报告。

## 安全清理

1. 当前文件未保存 → 提示先保存并中止；
2. 执行前另存一份独立备份 ``<目录>/<名字>_stray_backup_<时间戳>.blend``
   （``save_as_mainfile(copy=True)``，不覆盖原始文件、不切换当前文件）；
3. 备份成功（``os.path.isfile`` + 大小 > 0 + 备份路径 != 源路径）后才允许删除；
4. 删除前**重新扫描一遍**，只删掉的既是本次预览里的候选、又在复查里仍是 A 档的对象；
5. 只用 ``bpy.data.objects.remove(..., do_unlink=True)``（理由见
   :class:`HHZ_OT_cleanup_stray_blocks` 的注释），算符带 ``'UNDO'``，可 Ctrl+Z；
6. 不改其它物体的 Loc/Rot/Scale、Mesh、材质、骨骼、布尔修改器、
   Collection Instance 引用与偏移，不 Purge Orphan Data，不 Make Local。

## 结构

纯函数层（函数体内**没有 bpy**，只吃普通数据结构，见 :data:`PURE_API`）：
聚类、异常值、引用表、判定、报告文本全部在这里，无头也能测。
bpy 适配层（``collect_scene`` / ``scan`` / ``cleanup`` / ``write_report`` /
``locate_object``）只负责把 bpy 数据摊平成普通 dict、再把结论落回场景。
"""

import datetime
import hashlib
import math
import os
import re
import time

import bpy
from bpy.props import BoolProperty, CollectionProperty, StringProperty

from . import compat, pages

# --------------------------------------------------------------------- 常量

#: 参与几何判定的物体类型（空物体只当实例锚点，不算几何体）
GEOMETRY_TYPES = ('MESH', 'CURVE', 'SURFACE', 'META', 'FONT')

#: 名字特征（沿用 2.22.0 刀具判据的关键词表，小写比较）
STRAY_NAME_KEYWORDS = ("zml_cutter", "cutter", "boolean", "bool", "切割")

#: 判定档位
STATUS_NORMAL = "N"
STATUS_CANDIDATE = "A"
STATUS_BOOLEAN = "B"
STATUS_MANUAL = "C"
STATUS_EMPTY_BOOLEAN = "D"
STATUS_RETAIN = "E"
STATUS_UNKNOWN = "U"

STATUS_LABELS = {
    STATUS_NORMAL: "正常",
    STATUS_CANDIDATE: "可清理",
    STATUS_BOOLEAN: "布尔引用保护",
    STATUS_MANUAL: "需人工检查",
    STATUS_EMPTY_BOOLEAN: "空布尔修改器（只报告）",
    STATUS_RETAIN: "保留（巨型 / 组外资产）",
    STATUS_UNKNOWN: "无法确定归属",
}

STATUS_SUGGESTIONS = {
    STATUS_NORMAL: "无需处理",
    STATUS_CANDIDATE: "可在预览里勾掉后执行安全清理（会先备份）",
    STATUS_BOOLEAN: "不删；要清理得先在布尔修改器里换成别的切割体",
    STATUS_MANUAL: "先人工确认归属，再决定移动或删除",
    STATUS_EMPTY_BOOLEAN: "只报告；修布尔修改器本身，不动任何物体",
    STATUS_RETAIN: "保留；尺寸大或位置远都不作为删除依据",
    STATUS_UNKNOWN: "不删；先把它归到一个明确的集合里再复查",
}

#: 保护优先级：同一个物体在多处出现时取**最保护**的那一档
PROTECTION_ORDER = (
    STATUS_BOOLEAN, STATUS_MANUAL, STATUS_RETAIN, STATUS_UNKNOWN,
    STATUS_CANDIDATE, STATUS_NORMAL,
)

#: 局部聚类最少成员数：少于这个数就不做统计（否则中位数没有意义）
CLUSTER_MIN_MEMBERS = 4

#: 异常值判据（MAD / 中位数倍数）
MAD_K = 3.5
MEDIAN_FACTOR = 4.0
SIZE_FACTOR = 3.0

#: 巨型判据：局部中位尺寸的多少倍算「巨型」（只看尺寸，不看坐标）
GIANT_RATIO = 8.0

#: 整支偏离实例锚点的判据：到锚点的距离中位数 > 这个倍数 x 局部尺度
ANCHOR_RATIO = 20.0

#: 实例嵌套深度上限（防病态场景把递归打穿）
INSTANCE_DEPTH_LIMIT = 8

#: 根集合（Scene Collection）不算局部基准：用它等于用「场景整体中心」，被明令禁止
ROOT_CLUSTER_KEY = "__root__"

#: 预览弹窗最多画多少行（报告文件里是全量）
PREVIEW_ROW_LIMIT = 40

#: 报告文件名前缀
REPORT_PREFIX = "blender_stray_cleanup_report_"

#: 备份文件名后缀
BACKUP_SUFFIX = "_stray_backup_"

#: 报告子目录名（2.26.0：报告不再直接堆在 .blend 所在文件夹里）
REPORT_SUBDIR = "redkolab_reports"

#: 报告目录里最多保留多少份（超出按 mtime 轮转掉最旧的）
REPORT_KEEP_LIMIT = 10

#: 报告文件名的**严格**正则：轮转只认这个模式，其它任何文件一律不碰
REPORT_NAME_PATTERN = r"^blender_stray_cleanup_report_\d{8}-\d{6}\.txt$"

#: 最新一份报告的固定名（覆盖写，方便用户直接打开）
REPORT_LATEST_NAME = "latest.txt"

# ------------------------------------------------ 无影响证明常量（2.27.0）

#: 无影响证明里顶点比较的容差（浮点求值噪声远小于它，真实形状变化远大于它）
PROOF_TOLERANCE = 1e-6

#: 一次扫描最多证明多少个（刀具, 宿主）对；超出的标 ``unknown``、**一律不清理**
#: （真实场景刀具几百颗时，逐对求值会非常慢；宁可少删，不可错删）
PROOF_PAIR_LIMIT = 400

#: 证明类别
PROOF_FAR = "far"
PROOF_NO_EFFECT = "no_effect"
PROOF_AFFECTS = "affects"
PROOF_ENCLOSES = "encloses"
PROOF_UNKNOWN = "unknown"

#: 类别 -> 中文说明（面板 / 报告 / 预览共用一份）
PROOF_LABELS = {
    PROOF_FAR: "far（飞离宿主，AABB 不相交）",
    PROOF_NO_EFFECT: "no_effect（未作用在宿主表面，AABB 相交）",
    PROOF_AFFECTS: "affects（有影响，保护）",
    PROOF_ENCLOSES: "encloses（包住宿主，危险，保护）",
    PROOF_UNKNOWN: "unknown（没证明完，保护）",
}

#: 只报告、绝不清理的类别
PROOF_PROTECTED = (PROOF_AFFECTS, PROOF_ENCLOSES, PROOF_UNKNOWN)

#: 预览 / 报告「类别」列里 A 档游离体块的名字
CATEGORY_STRAY = "A 类游离"

#: 预览 / 报告「类别」列的占位（没有证明结果的非候选）
CATEGORY_NONE = "-"

#: 宿主顶点快照对比结果的三态文本
SNAPSHOT_SAME = "一致"
SNAPSHOT_DIFF = "不同"
SNAPSHOT_UNTESTED = "未测"

#: 同一秒里连写报告时，时间戳最多往后推多少秒找一个空位
REPORT_NAME_RETRY = 120

#: 纯函数清单：函数体内不允许出现 bpy（真机测试用 AST 断言，见 tools/blender_test.py）
PURE_API = (
    "median", "median_absolute_deviation", "robust_threshold", "distance",
    "median_center", "matrix_identity", "matrix_multiply", "point_apply",
    "format_vector", "format_number", "collection_depths", "subtree_objects",
    "build_reference_table", "instance_branches", "local_cluster_keys",
    "cluster_spatial_stats", "outlier_names", "branch_is_displaced",
    "classify_status", "is_anomaly", "analyze", "preview_counters",
    "candidate_names", "report_stamp", "report_file_name", "preview_rows",
    "report_lines", "cleanup_lines", "verdict_rank", "empty_boolean_rows",
    "key_is_root", "_shared_reasons", "_instance_notes", "_local_members",
    "_walk_instance", "_anomaly_block",
    # 2.26.0：报告轮转 + 应用宿主布尔
    "report_name_matches", "rotate_reports", "unique_report_name",
    "boolean_apply_groups", "cutter_pick_rows", "instance_impact",
    "instance_warning_lines", "apply_summary", "reason_kind",
    "apply_report_sections",
    # 2.27.0：无影响证明（AABB 预筛 / 顶点快照对比 / 类别合成 / 报告小节）
    "aabb_of", "aabb_intersects", "aabb_contains", "aabb_distance",
    "aabb_relation", "sorted_points", "vertex_digest", "compare_snapshots",
    "category_of_pair", "combine_pair_categories", "category_is_cleanable",
    "snapshot_text", "proof_counts", "cutter_proof_reason",
    "merge_proof_into_result", "proof_report_sections", "_proof_pair_block",
)

# ------------------------------------------------------------- 纯函数层开始


def median(values):
    """中位数（纯函数；空列表返回 0.0）。"""
    data = sorted(float(v) for v in values or ())
    if not data:
        return 0.0
    middle = len(data) // 2
    if len(data) % 2:
        return data[middle]
    return (data[middle - 1] + data[middle]) / 2.0


def median_absolute_deviation(values, center=None):
    """中位数绝对偏差 MAD（纯函数）。"""
    data = [float(v) for v in values or ()]
    if not data:
        return 0.0
    if center is None:
        center = median(data)
    return median([abs(value - center) for value in data])


def robust_threshold(values, k=MAD_K, factor=MEDIAN_FACTOR, floor=0.0):
    """把一组距离压成异常阈值（纯函数）。

    阈值 = ``max(中位数 + k x 1.4826 x MAD, 中位数 x factor, floor)``。
    三样本里任一条件成立才算异常，既不会被一串小抖动带跑，
    也不会因为「整组都挤在原点」而把正常物体当成异常。
    """
    data = [float(v) for v in values or ()]
    center = median(data)
    mad = median_absolute_deviation(data, center)
    sigma = 1.4826 * mad
    return {
        "median": center,
        "mad": mad,
        "sigma": sigma,
        "floor": float(floor or 0.0),
        "threshold": max(center + k * sigma, center * factor, float(floor or 0.0)),
    }


def distance(left, right):
    """两个三元点的欧氏距离（纯函数）。"""
    dx = float(left[0]) - float(right[0])
    dy = float(left[1]) - float(right[1])
    dz = float(left[2]) - float(right[2])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def median_center(points):
    """逐分量中位数得到的中心点（纯函数；对少量离群点不敏感）。"""
    data = list(points or ())
    if not data:
        return (0.0, 0.0, 0.0)
    return (
        median([point[0] for point in data]),
        median([point[1] for point in data]),
        median([point[2] for point in data]),
    )


def matrix_identity():
    """单位矩阵（行主序 16 元元组，纯函数）。"""
    return (1.0, 0.0, 0.0, 0.0,
            0.0, 1.0, 0.0, 0.0,
            0.0, 0.0, 1.0, 0.0,
            0.0, 0.0, 0.0, 1.0)


def matrix_multiply(left, right):
    """两个行主序 4x4 矩阵相乘（纯函数，用于逐实例展开嵌套实例变换）。"""
    a = tuple(float(v) for v in left)
    b = tuple(float(v) for v in right)
    result = [0.0] * 16
    for row in range(4):
        for column in range(4):
            total = 0.0
            for inner in range(4):
                total += a[row * 4 + inner] * b[inner * 4 + column]
            result[row * 4 + column] = total
    return tuple(result)


def point_apply(matrix, point):
    """把 4x4 矩阵作用在点上（纯函数；只算平移 + 线性部分，不做透视除法）。"""
    m = tuple(float(v) for v in matrix)
    x = float(point[0])
    y = float(point[1])
    z = float(point[2])
    return (
        m[0] * x + m[1] * y + m[2] * z + m[3],
        m[4] * x + m[5] * y + m[6] * z + m[7],
        m[8] * x + m[9] * y + m[10] * z + m[11],
    )


def format_vector(point):
    """三元点 -> 人读文本（纯函数）。"""
    return "({:.2f}, {:.2f}, {:.2f})".format(
        float(point[0]), float(point[1]), float(point[2]))


def format_number(value):
    """数字 -> 人读文本（纯函数；尺寸很长时用科学计数没意义，统一 3 位小数）。"""
    try:
        return "{:.3f}".format(float(value))
    except Exception:
        return "?"


def collection_depths(collections):
    """每个集合在树里的深度（纯函数；父子链有环时靠 guard 停住）。"""
    depths = {}
    for name in collections or ():
        depth = 0
        current = (collections.get(name) or {}).get("parent")
        guard = 0
        while current and current in collections and guard < 64:
            depth += 1
            current = (collections.get(current) or {}).get("parent")
            guard += 1
        depths[name] = depth
    return depths


def subtree_objects(collections, root, cache=None):
    """集合子树里的全部物体名（纯函数；visited 集合防循环引用）。"""
    if cache is not None and root in cache:
        return cache[root]
    found = []
    seen_names = set()
    seen_collections = set()
    stack = [root]
    while stack:
        current = stack.pop()
        if current in seen_collections:
            continue
        seen_collections.add(current)
        info = collections.get(current) or {}
        for name in info.get("objects") or ():
            if name in seen_names:
                continue
            seen_names.add(name)
            found.append(name)
        for child in info.get("children") or ():
            if child not in seen_collections:
                stack.append(child)
    if cache is not None:
        cache[root] = found
    return found


def build_reference_table(modifier_rows):
    """一次遍历建好布尔引用表（纯函数，O(N+M)）。

    ``modifier_rows`` 每项：``{"host", "modifier", "operation", "operand_type",
    "object", "collection_objects"}``。返回：

    * ``references``：``{被引用体: [{"host", "modifier", "operation"}, ...]}``
      —— 同时覆盖 ``operand_type == 'OBJECT'`` 的 ``mod.object`` 与
      ``'COLLECTION'`` 的 ``mod.collection.objects``；
    * ``empty_targets``：指向空对象的布尔修改器（D 档，只报告）；
    * ``modifier_count`` / ``referenced_count``：统计。
    """
    references = {}
    empty_targets = []
    modifier_count = 0
    for row in modifier_rows or ():
        if not row:
            continue
        modifier_count += 1
        host = row.get("host") or "?"
        modifier = row.get("modifier") or "?"
        operation = row.get("operation") or "?"
        operand_type = row.get("operand_type") or "OBJECT"
        if operand_type == "COLLECTION":
            targets = [name for name in (row.get("collection_objects") or ()) if name]
            if not targets:
                empty_targets.append({
                    "host": host, "modifier": modifier, "operation": operation,
                    "kind": "集合布尔但集合为空",
                })
        else:
            target = row.get("object")
            targets = [target] if target else []
            if not target:
                empty_targets.append({
                    "host": host, "modifier": modifier, "operation": operation,
                    "kind": "物体布尔但修改器指向空对象",
                })
        for name in targets:
            references.setdefault(name, []).append({
                "host": host, "modifier": modifier, "operation": operation,
            })
    return {
        "references": references,
        "empty_targets": empty_targets,
        "modifier_count": modifier_count,
        "referenced_count": len(references),
    }


def _walk_instance(accumulated, collection_name, records, collections, instances,
                   members, seen_names, seen_instances, depth, cache):
    """逐实例展开一个分支（内部函数，纯函数）。"""
    if depth > INSTANCE_DEPTH_LIMIT:
        return
    for name in subtree_objects(collections, collection_name, cache):
        if name in seen_names:
            continue
        record = records.get(name)
        if record is None:
            continue
        seen_names.add(name)
        nested = instances.get(name)
        point = point_apply(accumulated, record["center"])
        if nested:
            if name in seen_instances:
                # 循环实例：记住并跳过这一层，绝不无限递归
                continue
            seen_instances.add(name)
            _walk_instance(
                matrix_multiply(accumulated, record["matrix"]), nested,
                records, collections, instances, members, seen_names,
                seen_instances, depth + 1, cache)
            continue
        members.append({
            "name": name,
            "center": point,
            "size": max(float(v) for v in record["size"]) if record["size"] else 0.0,
            "mesh": record["type"] in GEOMETRY_TYPES,
        })
    return members


def instance_branches(records, collections, instances, cache=None):
    """把每个集合实例展开成一个独立分支（纯函数）。

    位置一律用 ``obj.matrix_world``（记录里的 ``matrix``）逐实例算：
    根实例 ``acc = 空物体 matrix_world``，嵌套实例
    ``acc = 父 acc x 子空物体 matrix_world``，成员位置 = ``acc`` 作用在
    该物体 ``matrix_world`` 下的包围盒中心上。**不同实例永远分开统计。**
    """
    branches = []
    for empty_name in sorted(instances or ()):
        collection_name = instances[empty_name]
        record = records.get(empty_name)
        if record is None or not collection_name:
            continue
        members = _walk_instance(
            record["matrix"], collection_name, records, collections, instances,
            [], set(), set([empty_name]), 0, cache)
        branches.append({
            "id": empty_name,
            "collection": collection_name,
            "anchor": record["center"],
            "matrix": record["matrix"],
            "members": members,
        })
    return branches


def _local_members(collections, collection_name, records, instanced, cache=None):
    """某个集合子树里、**没有**被实例化的几何物体名（纯函数）。"""
    result = []
    for name in subtree_objects(collections, collection_name, cache):
        record = records.get(name)
        if record is None:
            continue
        if record["type"] not in GEOMETRY_TYPES:
            continue
        if any(item in instanced for item in record["collections"]):
            continue
        result.append(name)
    return result


def local_cluster_keys(records, collections, instanced, cache=None):
    """给每个非实例物体定一个「局部基准集合」（纯函数）。

    规则（逐级上溯）：

    1. 物体所属集合里**最深**的那个；
    2. 该集合子树的几何成员 < :data:`CLUSTER_MIN_MEMBERS` 就往父集合走；
    3. 走到根集合（Scene Collection，``parent`` 为空）仍然不够 →
       :data:`ROOT_CLUSTER_KEY`，也就是「无法确定归属」——
       用根集合当基准等于用场景整体中心，被需求明令禁止。

    已经在实例分支里的物体不参与这套聚类（它们在分支里逐实例判断）。
    """
    depths = collection_depths(collections)
    keys = {}
    for name in sorted(records or ()):
        record = records[name]
        if record["type"] not in GEOMETRY_TYPES:
            continue
        owners = [item for item in record["collections"] if item in collections]
        if any(item in instanced for item in owners):
            continue
        if not owners:
            keys[name] = ROOT_CLUSTER_KEY
            continue
        owners.sort(key=lambda item: (-depths.get(item, 0), item))
        current = owners[0]
        guard = 0
        while current and guard < 64:
            if len(_local_members(collections, current, records, instanced, cache)) \
                    >= CLUSTER_MIN_MEMBERS:
                break
            current = (collections.get(current) or {}).get("parent")
            guard += 1
        if current and (collections.get(current) or {}).get("parent") is None:
            current = None
        keys[name] = current or ROOT_CLUSTER_KEY
    return keys


def cluster_spatial_stats(members):
    """一个局部簇的空间统计（纯函数；成员太少返回 ``None``）。

    输入 ``[{"name", "center", "size"}]``；输出中心、各成员到中心的距离、
    MAD 阈值与局部尺寸中位数。
    """
    mesh_members = [item for item in members or () if item.get("mesh", True)]
    if len(mesh_members) < CLUSTER_MIN_MEMBERS:
        return None
    centers = [item["center"] for item in mesh_members]
    sizes = [float(item.get("size") or 0.0) for item in mesh_members]
    center = median_center(centers)
    distances = [distance(point, center) for point in centers]
    size_median = median(sizes)
    stats = robust_threshold(distances, floor=size_median * SIZE_FACTOR)
    return {
        "center": center,
        "members": mesh_members,
        "distances": distances,
        "size_median": size_median,
        "stats": stats,
    }


def outlier_names(spatial):
    """簇内异常成员 ``{名字: 距离}``（纯函数）。"""
    if not spatial:
        return {}
    limit = spatial["stats"]["threshold"]
    return {
        item["name"]: span
        for item, span in zip(spatial["members"], spatial["distances"])
        if span > limit
    }


def branch_is_displaced(spatial, anchor, ratio=ANCHOR_RATIO):
    """整支是否明显偏离实例锚点（纯函数）。

    只用来报「整组一起飞了」（C 档，需人工检查），**永不作为删除依据**。
    判据是相对量：到锚点的距离中位数 > ``ratio`` x 局部尺度（实体尺寸中位数
    与簇半径里较大的那个），不是「坐标 > 某个绝对值」。
    """
    if not spatial:
        return False, 0.0, 0.0
    spans = [distance(item["center"], anchor) for item in spatial["members"]]
    span_median = median(spans)
    scale = max(spatial["size_median"], spatial["stats"]["median"], 1e-6)
    limit = float(ratio) * scale
    return span_median > limit, span_median, limit


def verdict_rank(status):
    """档位的保护强度（数字越小越保护，纯函数）。"""
    try:
        return PROTECTION_ORDER.index(status)
    except ValueError:
        return len(PROTECTION_ORDER)


def is_anomaly(record, factors):
    """这个物体算不算「异常体块」（纯函数）。

    硬证据（任一即可）：位置偏离局部主体、整支偏离实例锚点、尺寸被缩没。
    弱证据要凑够 2 条：隐藏 / 线框显示 / 名字像刀具 / 巨型线框板。
    单条「线框显示」不算异常 —— 场景里 515 个 WIRE 里绝大多数是正常刀具。
    """
    strong = bool(factors.get("outlier") or factors.get("branch_displaced")
                  or factors.get("degenerate"))
    medium = (int(bool(record.get("hidden"))) + int(bool(record.get("wire")))
              + int(bool(record.get("name_match"))) + int(bool(factors.get("giant_wire"))))
    return bool(strong or medium >= 2)


def classify_status(record, factors):
    """按 A/B/C/D/E/U 判定档位（纯函数），返回 ``(档位, 原因列表)``。"""
    reasons = []
    reference_count = int(factors.get("references") or 0)
    if reference_count:
        reasons.append("被 {} 个布尔修改器引用".format(reference_count))
        for host in (factors.get("hosts") or ())[:4]:
            reasons.append("宿主 {}".format(host))
        return STATUS_BOOLEAN, reasons

    children = record.get("children") or []
    if children:
        reasons.append("下面挂着 {} 个子物体".format(len(children)))
        return STATUS_MANUAL, reasons
    if record.get("parent"):
        reasons.append("有父级 {}".format(record["parent"]))
        return STATUS_MANUAL, reasons
    if factors.get("shared"):
        for text in (factors.get("shared_reasons") or ())[:3]:
            reasons.append(text)
        return STATUS_MANUAL, reasons
    if factors.get("giant"):
        reasons.append("尺寸是局部中位数的 {:.1f} 倍，按规则 E 保留".format(
            float(factors.get("giant_ratio") or 0.0)))
        return STATUS_RETAIN, reasons
    if not factors.get("outlier"):
        # 不是「相对自己人偏离」就不进 A 档：整组一起飞只报人工检查
        if factors.get("branch_displaced"):
            reasons.append("整组一起偏离实例锚点：先确认是移回原位还是删除，本工具不自动删")
            return STATUS_MANUAL, reasons
        if not factors.get("cluster_known"):
            reasons.append("局部基准不成立（归属集合成员太少或只有根集合）")
            return STATUS_UNKNOWN, reasons
        reasons.append("隐藏但位置在局部主体范围内")
        return STATUS_MANUAL, reasons
    if not record.get("hidden"):
        reasons.append("可见对象，位置偏离只作提示")
        return STATUS_MANUAL, reasons
    reasons.append("隐藏 + 偏离局部主体")
    reasons.append("无布尔引用、无子级、无共享依赖")
    return STATUS_CANDIDATE, reasons


def _shared_reasons(record, instanced):
    """共享依赖的具体原因（纯函数）。

    这里只放**真的会让删除牵连别人**的依赖：同一个网格数据被多个物体共用、
    物体同时挂在多个集合里。**「所在集合被实例引用」不算阻断** ——
    在这种班级场景里几乎每个体块都在某个被实例化的组里，把它当阻断项
    等于让 A 档永远为空（真机实测：3481 对象 / 939 个实例，A 档会是 0 个）。
    从被实例引用的集合里删掉一个游离体块，本来就是要同时修好所有实例。
    这一条只作为报告里的**提示**写进 :func:`_instance_notes`。
    """
    reasons = []
    collections = record.get("collections") or []
    if len(collections) > 1:
        reasons.append("同时属于 {} 个集合（跨集合共享）".format(len(collections)))
    if int(record.get("data_users") or 0) > 1:
        reasons.append("网格数据被 {} 个物体共用".format(record["data_users"]))
    return reasons


def _instance_notes(record, instanced):
    """「所在集合被实例引用」的提示（纯函数，只写进原因，不阻断）。"""
    notes = []
    for name in record.get("collections") or ():
        if name in instanced:
            notes.append("所在集合 {} 被实例引用，删除会同时影响这些实例".format(name))
            break
    count = len(record.get("instances") or ())
    if count:
        notes.append("位于 {} 个集合实例分支内".format(count))
    return notes


def analyze(records, collections, instances, modifier_rows, elapsed=0.0, meta=None,
            collection_count=None):
    """整条扫描管线（纯函数）：聚类 → 异常 → 引用 → 判定 → 报告数据。

    ``records``：``{物体名: 记录 dict}``，记录字段见 :func:`collect_scene`。
    ``collection_count``：用户口径的集合数（``len(bpy.data.collections)``，
    不含场景根集合）；不传就按 ``len(collections)`` 算。
    返回一个可以直接交给 UI / 报告渲染的 dict。
    """
    records = records or {}
    collections = collections or {}
    instances = instances or {}
    cache = {}
    table = build_reference_table(modifier_rows)
    references = table["references"]
    instanced = set(instances.values())

    sizes = [max(float(v) for v in record["size"]) if record["size"] else 0.0
             for record in records.values() if record["type"] in GEOMETRY_TYPES]
    scene_size_median = median(sizes)
    giant_limit = scene_size_median * GIANT_RATIO

    # ---- 1) 逐实例分支 ----
    branches = instance_branches(records, collections, instances, cache)
    branch_stats = {}
    for branch in branches:
        spatial = cluster_spatial_stats(branch["members"])
        displaced, span_median, span_limit = branch_is_displaced(
            spatial, branch["anchor"])
        branch_stats[branch["id"]] = {
            "spatial": spatial,
            "displaced": displaced,
            "anchor": branch["anchor"],
            "span_median": span_median,
            "span_limit": span_limit,
            "collection": branch["collection"],
            "member_count": len(branch["members"]),
        }

    # ---- 2) 普通局部簇 ----
    keys = local_cluster_keys(records, collections, instanced, cache)
    grouped = {}
    for name, key in keys.items():
        grouped.setdefault(key, []).append(name)
    cluster_stats = {}
    for key, names in grouped.items():
        members = [{"name": name, "center": records[name]["center"],
                    "size": max(float(v) for v in records[name]["size"]),
                    "mesh": True} for name in names]
        cluster_stats[key] = cluster_spatial_stats(members)

    # ---- 3) 逐物体判定 ----
    outlier_by_object = {}
    for key, spatial in cluster_stats.items():
        if not spatial:
            continue
        limit = spatial["stats"]["threshold"]
        for name, span in outlier_names(spatial).items():
            outlier_by_object[name] = ("集合 {}".format(key) if key != ROOT_CLUSTER_KEY
                                       else "场景根集合", span, limit)
    for branch in branches:
        info = branch_stats[branch["id"]]
        if not info["spatial"]:
            continue
        limit = info["spatial"]["stats"]["threshold"]
        for name, span in outlier_names(info["spatial"]).items():
            previous = outlier_by_object.get(name)
            if previous is None or span < previous[1]:
                outlier_by_object[name] = ("实例 {}".format(branch["id"]), span, limit)

    verdicts = {}
    anomalies = []
    for name in sorted(records):
        record = records[name]
        if record["type"] not in GEOMETRY_TYPES:
            continue
        owners = record.get("collections") or []
        shared_reasons = _shared_reasons(record, instanced)
        spatial_owner = outlier_by_object.get(name)
        outlier = spatial_owner is not None
        in_branch = any(item in instanced for item in owners)
        displaced = False
        branch_note = ""
        if in_branch:
            for branch_id in record.get("instances") or ():
                info = branch_stats.get(branch_id)
                if info and info["displaced"]:
                    displaced = True
                    branch_note = "实例 {} 整支偏离锚点 {:.1f}（阈值 {:.1f}）".format(
                        branch_id, info["span_median"], info["span_limit"])
                    break
        size_max = max(float(v) for v in record["size"]) if record["size"] else 0.0
        giant = bool(giant_limit > 0 and size_max > giant_limit)
        degenerate = bool(size_max <= max(1e-6, scene_size_median * 0.001))
        branch_known = any((branch_stats.get(item) or {}).get("spatial")
                           for item in (record.get("instances") or ()))
        factors = {
            "outlier": outlier,
            "branch_displaced": displaced,
            "degenerate": degenerate,
            "references": len(references.get(name) or ()),
            "hosts": sorted(set(item["host"] for item in references.get(name) or ())),
            "shared": bool(shared_reasons),
            "shared_reasons": shared_reasons,
            "giant": giant,
            "giant_ratio": (size_max / scene_size_median) if scene_size_median else 0.0,
            "giant_wire": bool(giant and record.get("wire")),
            "cluster_known": bool(outlier or branch_known
                                  or not key_is_root(keys.get(name))),
        }
        if factors["references"]:
            status, reasons = classify_status(record, factors)
            if status == STATUS_BOOLEAN and not is_anomaly(record, factors):
                # 正常干活的刀具：不算异常，只在统计里计入「被布尔引用」
                verdicts[name] = {"status": STATUS_BOOLEAN, "reasons": reasons,
                                  "listed": False, "factors": factors}
                continue
        if not is_anomaly(record, factors):
            verdicts[name] = {"status": STATUS_NORMAL, "reasons": [], "listed": False,
                              "factors": factors}
            continue
        status, reasons = classify_status(record, factors)
        if outlier and spatial_owner:
            reasons.insert(0, "距离局部基准「{}」中心 {:.1f}（阈值 {:.1f}）".format(
                spatial_owner[0], spatial_owner[1], spatial_owner[2]))
        if displaced and branch_note:
            reasons.insert(0, branch_note)
        for note in _instance_notes(record, instanced):
            reasons.append(note)
        if degenerate:
            reasons.append("包围盒尺寸接近 0（{:.4f}）".format(size_max))
        verdicts[name] = {"status": status, "reasons": reasons, "listed": True,
                          "factors": factors}
        anomalies.append({
            "name": name,
            "status": status,
            "status_label": STATUS_LABELS.get(status, status),
            "suggestion": STATUS_SUGGESTIONS.get(status, ""),
            "collections": list(owners),
            "loc": record["center"],
            "size": record["size"],
            "hidden": bool(record.get("hidden")),
            "wire": bool(record.get("wire")),
            "display": record.get("display") or "",
            "reference_count": factors["references"],
            "hosts": factors["hosts"],
            "reasons": [text for text in reasons if text],
            "cluster": spatial_owner[0] if spatial_owner else (
                "实例" if in_branch else keys.get(name, ROOT_CLUSTER_KEY)),
            "size_max": size_max,
        })

    order = {STATUS_CANDIDATE: 0, STATUS_BOOLEAN: 1, STATUS_MANUAL: 2,
             STATUS_RETAIN: 3, STATUS_UNKNOWN: 4}
    anomalies.sort(key=lambda item: (order.get(item["status"], 9),
                                     -float(item["size_max"]), item["name"]))

    candidates = [item["name"] for item in anomalies if item["status"] == STATUS_CANDIDATE]
    counters = {
        "total": len(records),
        "geometry": len([1 for record in records.values()
                         if record["type"] in GEOMETRY_TYPES]),
        "meshes": len([1 for record in records.values() if record["type"] == 'MESH']),
        "collections": (len(collections) if collection_count is None
                        else int(collection_count)),
        "instances": len(instances),
        "boolean_modifiers": table["modifier_count"],
        "referenced_cutters": table["referenced_count"],
        "hidden": len([1 for record in records.values() if record.get("hidden")]),
        "wire": len([1 for record in records.values() if record.get("wire")]),
        "empty_boolean": len(table["empty_targets"]),
        "anomalies": len(anomalies),
        "candidates": len(candidates),
        "protected": len([1 for item in anomalies if item["status"] == STATUS_BOOLEAN]),
        "manual": len([1 for item in anomalies if item["status"] == STATUS_MANUAL]),
        "retained": len([1 for item in anomalies if item["status"] == STATUS_RETAIN]),
        "unknown": len([1 for item in anomalies if item["status"] == STATUS_UNKNOWN]),
        "clusters": len([1 for key in cluster_stats if key != ROOT_CLUSTER_KEY]),
        "branches": len(branches),
    }
    return {
        "counters": counters,
        "anomalies": anomalies,
        "candidates": candidates,
        "verdicts": verdicts,
        "references": references,
        "empty_targets": table["empty_targets"],
        "clusters": {key: {"members": len(items)} for key, items in grouped.items()},
        "branches": [{"id": branch["id"], "collection": branch["collection"],
                      "anchor": branch["anchor"],
                      "member_count": branch_stats[branch["id"]]["member_count"],
                      "displaced": branch_stats[branch["id"]]["displaced"],
                      "span_median": branch_stats[branch["id"]]["span_median"],
                      "span_limit": branch_stats[branch["id"]]["span_limit"]}
                     for branch in branches],
        "scene_size_median": scene_size_median,
        "giant_limit": giant_limit,
        "elapsed": float(elapsed or 0.0),
        "meta": dict(meta or {}),
        "deleted": [],
        "backup": "",
    }


def key_is_root(key):
    """局部基准是否是「根集合」（纯函数）。"""
    return (not key) or key == ROOT_CLUSTER_KEY


def preview_counters(result):
    """预览弹窗顶部要显示的六个数字（纯函数）。"""
    counters = (result or {}).get("counters") or {}
    return {
        "total": counters.get("total", 0),
        "anomalies": counters.get("anomalies", 0),
        "candidates": counters.get("candidates", 0),
        "protected": counters.get("protected", 0),
        "manual": counters.get("manual", 0),
        "unknown": counters.get("unknown", 0),
        "retained": counters.get("retained", 0),
        "empty_boolean": counters.get("empty_boolean", 0),
    }


def candidate_names(result):
    """当前**允许自动删除**的对象名（纯函数；只有 A 档）。"""
    return list((result or {}).get("candidates") or ())


def preview_rows(result, limit=PREVIEW_ROW_LIMIT):
    """预览弹窗每一行的数据（纯函数）。

    2.27.0 起同一张表里 A 档游离体块与「已证明无效的刀具」并列，每行多两列：
    **类别**（A 类游离 / far / no_effect / affects / encloses / unknown）与
    **宿主顶点快照**（一致 / 不同 / 未测）。可删除的只有
    ``status == 'A'`` 的行和已证明 ``far`` / ``no_effect`` 的行。
    """
    rows = []
    for item in ((result or {}).get("anomalies") or ())[:limit]:
        status = item["status"]
        category = item.get("category") or (
            CATEGORY_STRAY if status == STATUS_CANDIDATE else CATEGORY_NONE)
        snapshot = item.get("snapshot") or SNAPSHOT_UNTESTED
        proof_hosts = item.get("proof_hosts") or item.get("hosts") or []
        deletable = bool(status == STATUS_CANDIDATE
                         or item.get("category") in (PROOF_FAR, PROOF_NO_EFFECT))
        rows.append({
            "name": item["name"],
            "status": status,
            "status_label": item["status_label"],
            "category": category,
            "category_label": item.get("category_label")
            or PROOF_LABELS.get(category, ""),
            "snapshot": snapshot,
            "proof_hosts": ", ".join(proof_hosts) or "-",
            "proof_distance": format_number(item.get("proof_distance") or 0.0),
            "proof_reason": item.get("proof_reason") or "-",
            "collections": ", ".join(item["collections"]) or "(无集合)",
            "loc": format_vector(item["loc"]),
            "size": format_vector(item["size"]),
            "hidden": "是" if item["hidden"] else "否",
            "wire": "是" if item["wire"] else "否",
            "reference_count": item["reference_count"],
            "hosts": ", ".join(item["hosts"]) or "-",
            "reasons": "；".join(item["reasons"]) or "-",
            "suggestion": item["suggestion"],
            "deletable": deletable,
        })
    return rows


def report_stamp(moment=None):
    """报告文件名里的时间戳 ``YYYYmmdd-HHMMSS``（纯函数）。"""
    moment = moment or datetime.datetime.now()
    return moment.strftime("%Y%m%d-%H%M%S")


def report_file_name(stamp=None):
    """报告文件名（纯函数）。"""
    return "{}{}.txt".format(REPORT_PREFIX, stamp or report_stamp())


def empty_boolean_rows(result):
    """D 档清单（纯函数）：指向空对象的布尔修改器。"""
    return list((result or {}).get("empty_targets") or ())


def _anomaly_block(item, index):
    """单个异常对象的报告块（纯函数）。"""
    lines = [
        "  [{}] {}".format(index, item["name"]),
        "      档位      : {} - {}".format(item["status"], item["status_label"]),
        "      所属集合  : {}".format(", ".join(item["collections"]) or "(无集合)"),
        "      世界坐标  : {}".format(format_vector(item["loc"])),
        "      包围盒尺寸: {}".format(format_vector(item["size"])),
        "      隐藏      : {}   线框显示: {}   显示类型: {}".format(
            "是" if item["hidden"] else "否",
            "是" if item["wire"] else "否",
            item["display"] or "-"),
        "      布尔引用  : {} 个    宿主: {}".format(
            item["reference_count"], ", ".join(item["hosts"]) or "-"),
        "      判定局部基准: {}".format(item["cluster"] or ROOT_CLUSTER_KEY),
        "      判定原因  : {}".format("；".join(item["reasons"]) or "-"),
        "      建议处理  : {}".format(item["suggestion"]),
    ]
    return lines


def report_lines(result, title="扫描报告", extra=None):
    """整份报告正文（纯函数，返回行列表）。"""
    result = result or {}
    counters = (result or {}).get("counters") or {}
    meta = (result or {}).get("meta") or {}
    lines = []
    lines.append("=" * 78)
    lines.append("红红子lab 场景维护 - {}".format(title))
    lines.append("=" * 78)
    lines.append("")

    lines.append("--- 一、场景基本信息 ---")
    lines.append("  生成时间      : {}".format(meta.get("time") or ""))
    lines.append("  Blender 版本  : {}".format(meta.get("blender") or ""))
    lines.append("  插件版本      : {}".format(meta.get("addon") or ""))
    lines.append("  当前 .blend   : {}".format(meta.get("filepath") or "(未保存)"))
    lines.append("  对象总数      : {}".format(counters.get("total", 0)))
    lines.append("  网格对象      : {}".format(counters.get("meshes", 0)))
    lines.append("  集合数        : {}".format(counters.get("collections", 0)))
    lines.append("  集合实例空物体: {}".format(counters.get("instances", 0)))
    lines.append("  布尔修改器    : {}".format(counters.get("boolean_modifiers", 0)))
    lines.append("  被引用的切割体: {}".format(counters.get("referenced_cutters", 0)))
    lines.append("  视口隐藏对象  : {}".format(counters.get("hidden", 0)))
    lines.append("  WIRE 显示对象 : {}".format(counters.get("wire", 0)))
    lines.append("  空布尔修改器  : {}".format(counters.get("empty_boolean", 0)))
    lines.append("  库链接对象    : {}".format(meta.get("linked") or 0))
    lines.append("")

    lines.append("--- 二、扫描统计 ---")
    lines.append("  扫描耗时      : {:.3f} 秒".format(float(result.get("elapsed") or 0.0)))
    lines.append("  参与判定的几何物体: {}".format(counters.get("geometry", 0)))
    lines.append("  局部簇数量    : {}（不含根集合）".format(counters.get("clusters", 0)))
    lines.append("  实例分支数量  : {}".format(counters.get("branches", 0)))
    lines.append("  异常体块数    : {}".format(counters.get("anomalies", 0)))
    lines.append("  安全候选数    : {}".format(counters.get("candidates", 0)))
    lines.append("  被布尔引用数  : {}".format(counters.get("protected", 0)))
    lines.append("  需人工检查数  : {}".format(counters.get("manual", 0)))
    lines.append("  保留（巨型）  : {}".format(counters.get("retained", 0)))
    lines.append("  无法确定归属数: {}".format(counters.get("unknown", 0)))
    lines.append("  局部尺寸中位数: {}    巨型阈值: {}".format(
        format_number(result.get("scene_size_median")), format_number(result.get("giant_limit"))))
    lines.append("")

    lines.append("--- 三、异常对象完整清单（按档位排序）---")
    lines.append("  说明：A 可清理 / B 布尔引用保护 / C 需人工检查 / E 保留 / U 无法确定归属")
    anomalies = (result or {}).get("anomalies") or []
    if not anomalies:
        lines.append("  （无）")
    for index, item in enumerate(anomalies, 1):
        lines.extend(_anomaly_block(item, index))
        lines.append("")
    lines.append("")

    lines.append("--- 四、布尔引用关系 ---")
    references = (result or {}).get("references") or {}
    lines.append("  被引用的切割体 {} 个；下列每一行都是「谁引用了谁」".format(len(references)))
    for name in sorted(references):
        hosts = references[name]
        host_names = sorted(set(item["host"] for item in hosts))
        lines.append("  {} <- {} 个宿主: {}".format(
            name, len(host_names), ", ".join(host_names)))
        for host in hosts:
            lines.append("        宿主 {} 的修改器 {}（{}）".format(
                host["host"], host["modifier"], host["operation"]))
    lines.append("")

    lines.append("--- 五、D 档：原本就指向空对象的布尔修改器（只报告，不清理）---")
    empty_rows = (result or {}).get("empty_targets") or []
    if not empty_rows:
        lines.append("  （无）")
    for row in empty_rows:
        lines.append("  {} 的修改器 {}（{}）：{}".format(
            row["host"], row["modifier"], row["operation"], row["kind"]))
    lines.append("")

    lines.append("--- 六、安全候选（A 档游离体块 + 已证明无效的刀具）---")
    candidates = (result or {}).get("candidates") or []
    if not candidates:
        lines.append("  （无）")
    for name in candidates:
        lines.append("  {}".format(name))
    lines.append("")

    lines.append("--- 七、跳过 / 受保护对象及原因 ---")
    candidate_set = set(candidates)
    skipped = [item for item in anomalies if item["name"] not in candidate_set]
    if not skipped:
        lines.append("  （无）")
    for item in skipped:
        lines.append("  [{}{}] {}  原因: {}".format(
            "B" if item["status"] == STATUS_BOOLEAN else item["status"],
            "", item["name"], "；".join(item["reasons"]) or "-"))
    lines.append("")

    lines.append("--- 八、实际删除记录 ---")
    deleted = (result or {}).get("deleted") or []
    if not deleted:
        lines.append("  （本次没有删除任何对象）")
    for item in deleted:
        lines.append("  {}  坐标 {}  集合 {}  原因 {}".format(
            item.get("name"), format_vector(item.get("loc") or (0, 0, 0)),
            ", ".join(item.get("collections") or ()) or "(无集合)",
            item.get("reason") or ""))
    lines.append("")

    lines.append("--- 九、备份路径与执行结果 ---")
    lines.append("  备份文件      : {}".format((result or {}).get("backup") or "(本次未备份)"))
    lines.append("  执行结果      : {}".format(
        (result or {}).get("outcome") or "仅扫描，未修改场景"))
    for line in (extra or ()):
        lines.append("  {}".format(line))
    lines.append("")
    lines.extend(apply_report_sections(result))
    lines.extend(proof_report_sections(result))
    lines.append("说明：本插件原本没有 DeepSeek / API 接口，这个功能纯本地实现，"
                 "API 不可用时也能完整工作。")
    return lines


def cleanup_lines(deleted, blocked, backup, skipped_names):
    """清理结果的补充行（纯函数）。"""
    lines = [
        "删除成功 {} 个".format(len(deleted)),
        "执行前复查被挡下 {} 个{}".format(
            len(blocked), ("：" + ", ".join(skipped_names[:8])) if skipped_names else ""),
        "备份 {}".format(backup or "(未备份)"),
    ]
    return lines


# ------------------------------------------- 报告目录 / 轮转（纯函数，2.26.0）


def report_name_matches(name):
    """是不是本模块自己写的报告文件名（纯函数）。

    用 :data:`REPORT_NAME_PATTERN` **严格**匹配 —— 自动轮转只认这一种名字，
    用户自己的 .txt、别的插件的报告、``latest.txt`` 全都不在这个模式里，
    所以永远不会被删。
    """
    return bool(re.match(REPORT_NAME_PATTERN, name or ""))


def rotate_reports(entries, keep=REPORT_KEEP_LIMIT):
    """轮转计划：返回**该删除**的报告文件名（纯函数，从旧到新）。

    ``entries`` 是 ``[(文件名, mtime)]``。先按 :func:`report_name_matches`
    过滤，**非本模块命名的条目直接不参与**；再按 ``(mtime, 名字)`` 倒序保留
    最近 ``keep`` 份，剩下的进删除名单（顺序 = 从旧到新的删除顺序）。
    """
    owned = [(str(name), float(mtime)) for name, mtime in (entries or ())
             if report_name_matches(name)]
    owned.sort(key=lambda item: (item[1], item[0]), reverse=True)
    keep = max(int(keep), 0)
    return [name for name, _mtime in reversed(owned[keep:])]


def unique_report_name(taken, moment=None):
    """挑一个没被占用的报告文件名（纯函数）。

    ``taken`` 接收文件名、返回它是否已存在。同一秒里连写两份报告
    （先扫描报告、再清理报告）时把**时间戳往后推 1 秒**，而不是加
    ``-1`` 后缀 —— 这样所有报告文件名都严格匹配
    :data:`REPORT_NAME_PATTERN`，自动轮转不会漏掉它们。
    """
    moment = moment or datetime.datetime.now()
    for offset in range(REPORT_NAME_RETRY):
        name = report_file_name(
            report_stamp(moment + datetime.timedelta(seconds=offset)))
        if not taken(name):
            return name
    return report_file_name(
        report_stamp(moment + datetime.timedelta(seconds=REPORT_NAME_RETRY)))


# ------------------------------------- 应用宿主布尔并删除刀具（纯函数，2.26.0）


def boolean_apply_groups(references, picked_names):
    """把勾选的刀具压成「宿主 + 修改器」组（纯函数）。

    同一个布尔修改器可能一次引用多个被勾选的刀具（``operand_type ==
    'COLLECTION'`` 的集合布尔就是这样），所以按 ``(宿主, 修改器)`` 去重：
    每组只 ``modifier_apply`` **一次**，组内所有刀具共享这一次的结果。

    返回 ``(groups, missing)``。``groups`` 每项
    ``{"host", "modifier", "operation", "cutters"}``；``missing`` 是勾选了、
    但本次重建出来的引用表里已经没有宿主的刀具名 —— 这些**一律不删**
    （场景已经变了，绝不拿旧结论动东西）。
    """
    order = []
    groups = {}
    missing = []
    for name in picked_names or ():
        entries = references.get(name) or ()
        if not entries:
            missing.append(name)
            continue
        for entry in entries:
            host = entry.get("host") or "?"
            modifier = entry.get("modifier") or "?"
            key = (host, modifier)
            if key not in groups:
                groups[key] = {
                    "host": host,
                    "modifier": modifier,
                    "operation": entry.get("operation") or "?",
                    "cutters": [],
                }
                order.append(key)
            cutters = groups[key]["cutters"]
            if name not in cutters:
                cutters.append(name)
    return [groups[key] for key in order], missing


def cutter_pick_rows(result):
    """「应用宿主布尔并删除刀具」预览里的逐行数据（纯函数）。

    只有 **B 档**（被布尔引用，真有宿主可应用）的行 ``selectable=True``；
    A / C / E / U 与 D 档一律 ``selectable=False``，弹窗里**只显示原因**、
    不画勾选框。B 档排在前面 —— 否则 A 档一多，勾选框会被挤出 40 行的窗口。
    """
    rows = []
    for item in (result or {}).get("anomalies") or ():
        status = item.get("status")
        hosts = list(item.get("hosts") or ())
        rows.append({
            "name": item.get("name") or "?",
            "status": status,
            "status_label": item.get("status_label") or status,
            "hosts": hosts,
            "host_text": ", ".join(hosts) or "-",
            "reference_count": int(item.get("reference_count") or 0),
            "selectable": status == STATUS_BOOLEAN and bool(hosts),
            "reasons": "；".join(item.get("reasons") or ()) or "-",
            "loc": format_vector(item.get("loc") or (0.0, 0.0, 0.0)),
            "collections": ", ".join(item.get("collections") or ()) or "(无集合)",
        })
    for entry in empty_boolean_rows(result):
        rows.append({
            "name": "{} 的修改器 {}".format(entry.get("host") or "?",
                                            entry.get("modifier") or "?"),
            "status": STATUS_EMPTY_BOOLEAN,
            "status_label": STATUS_LABELS.get(STATUS_EMPTY_BOOLEAN, ""),
            "hosts": [],
            "host_text": entry.get("host") or "-",
            "reference_count": 0,
            "selectable": False,
            "reasons": entry.get("kind") or "-",
            "loc": "",
            "collections": "",
        })
    rows.sort(key=lambda row: (0 if row["selectable"] else 1, row["name"]))
    return rows


def instance_impact(host_collections, branch_rows):
    """哪些宿主的所在集合被集合实例引用，以及受影响的实例（纯函数）。

    ``host_collections``：``{宿主名: [集合名, ...]}``；
    ``branch_rows``：扫描结果里的 ``branches``（每项有 ``id`` 与 ``collection``）。
    返回 ``{宿主名: [{"collection": 集合名, "instances": [实例空物体名, ...]}]}``。
    """
    by_collection = {}
    for branch in branch_rows or ():
        collection = branch.get("collection")
        if not collection:
            continue
        by_collection.setdefault(collection, []).append(branch.get("id") or "?")
    impact = {}
    for host, names in (host_collections or {}).items():
        hits = []
        for name in names or ():
            instances = by_collection.get(name)
            if instances:
                hits.append({"collection": name,
                             "instances": sorted(set(instances))})
        if hits:
            impact[host] = hits
    return impact


def instance_warning_lines(impact):
    """实例引用警告文案（纯函数）：确认框与报告共用同一段文字。

    文案**点名**宿主、集合与实例空物体 —— 用户选了「被实例引用的宿主照常处理」
    这条（C 版），那就必须让他看清楚会连带影响谁。
    """
    if not impact:
        return []
    names = sorted(impact)
    lines = ["注意：以下宿主的集合被实例引用，应用布尔会影响所有实例：{}".format(
        ", ".join(names))]
    for host in names:
        for hit in impact[host]:
            shown = hit["instances"][:6]
            tail = "..." if len(hit["instances"]) > len(shown) else ""
            lines.append("  {} -> 集合 {}（实例 {} 个：{}{}）".format(
                host, hit["collection"], len(hit["instances"]),
                ", ".join(shown), tail))
    return lines


def apply_summary(apply_rows, deleted, kept):
    """「应用宿主布尔并删除刀具」的四个汇总数字（纯函数）。"""
    rows = list(apply_rows or ())
    return {
        "applied": len([1 for row in rows if row.get("applied")]),
        "skipped": len([1 for row in rows if not row.get("applied")]),
        "deleted": len(list(deleted or ())),
        "kept": len(list(kept or ())),
    }


def reason_kind(reason):
    """把跳过原因归成几类（纯函数，汇总里做原因分类统计用）。"""
    text = reason or ""
    for token, kind in (
        ("多用户", "网格数据多用户"),
        ("形态键", "带形态键 Shape Keys"),
        ("不是网格", "宿主非网格"),
        ("库链接", "宿主来自库链接"),
        ("找不到修改器", "修改器已不在"),
        ("已经不是布尔", "修改器已不是布尔"),
        ("不存在", "对象或宿主不存在"),
        ("已经被应用", "修改器已被应用"),
        ("应用失败", "modifier_apply 失败"),
        ("仍然存在", "应用后修改器仍在"),
        ("场景已变化", "场景已变化"),
    ):
        if token in text:
            return kind
    return "其它原因"


def apply_report_sections(result):
    """「应用宿主布尔 / 已删除刀具 / 保留未删 / 汇总」四节（纯函数，行列表）。"""
    result = result or {}
    rows = list(result.get("apply_rows") or ())
    deleted = list(result.get("deleted_cutters") or ())
    kept = list(result.get("kept_cutters") or ())
    impact = result.get("instance_impact") or {}
    summary = apply_summary(rows, deleted, kept)
    lines = []

    lines.append("--- 十、应用宿主布尔 ---")
    if not rows:
        lines.append("  （本次没有执行「应用宿主布尔并删除刀具」）")
    for text in instance_warning_lines(impact):
        lines.append(text)
    for row in rows:
        lines.append("  宿主 {} 的修改器 {}（{}）-> {}".format(
            row.get("host") or "?", row.get("modifier") or "?",
            row.get("operation") or "?",
            "成功" if row.get("applied") else "跳过：{}".format(row.get("reason") or "-")))
        if row.get("cutters"):
            lines.append("        覆盖刀具: {}".format(", ".join(row["cutters"])))
        lines.append("        是否影响实例: {}".format(
            "；".join(row.get("instances") or ()) if row.get("instances") else "否"))
    lines.append("")

    lines.append("--- 十一、已删除刀具 ---")
    if not deleted:
        lines.append("  （本次没有删除任何刀具）")
    for item in deleted:
        lines.append("  {}  坐标 {}  集合 {}".format(
            item.get("name") or "?", format_vector(item.get("loc") or (0.0, 0.0, 0.0)),
            ", ".join(item.get("collections") or ()) or "(无集合)"))
    lines.append("")

    lines.append("--- 十二、保留未删（原因）---")
    if not kept:
        lines.append("  （无）")
    for item in kept:
        lines.append("  {}  坐标 {}  集合 {}  原因 {}".format(
            item.get("name") or "?", format_vector(item.get("loc") or (0.0, 0.0, 0.0)),
            ", ".join(item.get("collections") or ()) or "(无集合)",
            item.get("reason") or "-"))
    lines.append("")

    lines.append("--- 十三、应用布尔汇总 ---")
    lines.append("  应用修改器 {} 个 / 删除刀具 {} 个 / 跳过 {} 个（保留刀具 {} 个）".format(
        summary["applied"], summary["deleted"], summary["skipped"], summary["kept"]))
    kinds = {}
    for row in rows:
        if row.get("applied"):
            continue
        kind = reason_kind(row.get("reason"))
        kinds[kind] = kinds.get(kind, 0) + 1
    for item in kept:
        kind = reason_kind(item.get("reason"))
        kinds[kind] = kinds.get(kind, 0) + 1
    if kinds:
        lines.append("  跳过原因分类: {}".format(
            "；".join("{} {} 个".format(kind, count)
                     for kind, count in sorted(kinds.items()))))
    lines.append("")
    return lines


# ------------------------------------------- 无影响证明（纯函数，2.27.0）


def aabb_of(center, size):
    """``(中心, 尺寸)`` -> ``((minx, miny, minz), (maxx, maxy, maxz))``（纯函数）。"""
    try:
        center = tuple(float(value) for value in (center or ()))
        size = tuple(abs(float(value)) for value in (size or ()))
    except (TypeError, ValueError):
        return ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
    if len(center) != 3 or len(size) != 3:
        return ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
    low = tuple(center[index] - size[index] / 2.0 for index in range(3))
    high = tuple(center[index] + size[index] / 2.0 for index in range(3))
    return (low, high)


def aabb_intersects(left, right, tolerance=0.0):
    """两个 AABB 是否相交（纯函数；``tolerance`` 让判据更严格）。"""
    if not left or not right:
        return False
    slack = float(tolerance)
    for index in range(3):
        if left[1][index] < right[0][index] + slack:
            return False
        if right[1][index] < left[0][index] + slack:
            return False
    return True


def aabb_contains(outer, inner, tolerance=0.0):
    """``outer`` 是否完全包住 ``inner``（纯函数）。"""
    if not outer or not inner:
        return False
    slack = float(tolerance)
    for index in range(3):
        if inner[0][index] < outer[0][index] - slack:
            return False
        if inner[1][index] > outer[1][index] + slack:
            return False
    return True


def aabb_distance(left, right):
    """两个 AABB 之间的最近距离（纯函数；相交或接触返回 0.0）。"""
    if not left or not right:
        return 0.0
    total = 0.0
    for index in range(3):
        low = max(left[0][index], right[0][index])
        high = min(left[1][index], right[1][index])
        gap = low - high
        if gap > 0.0:
            total += gap * gap
    return math.sqrt(total)


def aabb_relation(cutter_box, host_box):
    """刀具 AABB 与宿主 AABB 的关系（纯函数），返回 ``(关系, 距离)``。

    关系只有三种：``'far'``（不相交）/ ``'encloses'``（相交且刀具包住宿主）/
    ``'overlap'``（其它相交）。这只是**预筛**，最终结论一律以顶点快照对比为准。
    """
    if not cutter_box or not host_box:
        return "overlap", 0.0
    span = aabb_distance(cutter_box, host_box)
    if not aabb_intersects(cutter_box, host_box):
        return "far", span
    if aabb_contains(cutter_box, host_box):
        return "encloses", 0.0
    return "overlap", 0.0


def sorted_points(points):
    """把顶点坐标按固定顺序排好（纯函数）。

    布尔求解器会重新编号顶点，所以「逐项比较」必须先排序 ——
    否则同一份几何只要顶点顺序变了就会被误判成「有影响」（那只会更保守，
    但会白白保护一大堆其实无效的刀具）。
    """
    cleaned = []
    for point in points or ():
        try:
            cleaned.append((float(point[0]), float(point[1]), float(point[2])))
        except (TypeError, ValueError, IndexError):
            continue
    cleaned.sort()
    return cleaned


def vertex_digest(points, tolerance=PROOF_TOLERANCE):
    """顶点快照摘要（纯函数）：排序后按容差精度量化再 sha256。"""
    quantum = max(abs(float(tolerance)), 1e-9)
    chunks = []
    for point in sorted_points(points):
        chunks.append("{},{},{}".format(
            int(round(point[0] / quantum)),
            int(round(point[1] / quantum)),
            int(round(point[2] / quantum))))
    return hashlib.sha256(";".join(chunks).encode("utf-8")).hexdigest()[:16]


def compare_snapshots(before, after, tolerance=PROOF_TOLERANCE):
    """逐顶点比较两个求值网格快照（纯函数）。

    快照是 ``{"points": [(x, y, z), ...], "polygons": 面数}``。判据**全部**满足
    才算「没有影响」：

    1. 顶点数相同；
    2. 排序后逐项坐标差 <= ``tolerance``；
    3. 面数相同（顶点一样但面不一样也是变了，宁可多保护）。

    返回 dict：``identical`` / ``reason`` / ``before_count`` / ``after_count`` /
    ``before_polygons`` / ``after_polygons`` / ``max_delta`` / ``before_digest`` /
    ``after_digest``。
    """
    before = before or {}
    after = after or {}
    before_points = list(before.get("points") or ())
    after_points = list(after.get("points") or ())
    report = {
        "identical": False,
        "reason": "",
        "before_count": len(before_points),
        "after_count": len(after_points),
        "before_polygons": int(before.get("polygons") or 0),
        "after_polygons": int(after.get("polygons") or 0),
        "max_delta": 0.0,
        "before_digest": vertex_digest(before_points, tolerance),
        "after_digest": vertex_digest(after_points, tolerance),
    }
    if report["before_count"] != report["after_count"]:
        report["reason"] = "顶点数不同（{} vs {}）".format(
            report["before_count"], report["after_count"])
        return report
    if report["before_polygons"] != report["after_polygons"]:
        report["reason"] = "面数不同（{} vs {}）".format(
            report["before_polygons"], report["after_polygons"])
        return report
    limit = float(tolerance)
    worst = 0.0
    for index, (left, right) in enumerate(zip(sorted_points(before_points),
                                              sorted_points(after_points))):
        for axis in range(3):
            delta = abs(left[axis] - right[axis])
            if delta > worst:
                worst = delta
            if delta > limit:
                report["max_delta"] = worst
                report["reason"] = "第 {} 个顶点坐标差 {:.3e} > 容差 {:g}".format(
                    index, delta, limit)
                return report
    report["max_delta"] = worst
    report["identical"] = True
    report["reason"] = "顶点数 / 面数相同，{} 个顶点逐项一致（最大偏差 {:.3e}）".format(
        report["before_count"], worst)
    return report


def category_of_pair(relation, proof):
    """一个（刀具, 宿主）对的类别（纯函数）。"""
    if not proof or not proof.get("proved"):
        return PROOF_UNKNOWN
    if not proof.get("identical"):
        return PROOF_AFFECTS
    if relation == "encloses":
        return PROOF_ENCLOSES
    if relation == "far":
        return PROOF_FAR
    return PROOF_NO_EFFECT


def combine_pair_categories(categories):
    """一颗刀具在它**全部**宿主上的类别（纯函数）。

    多宿主取最保守的那一个：只要有一台有影响 / 危险 / 没证明完，
    这颗刀具整体不清理。
    """
    seen = [value for value in (categories or ()) if value]
    if not seen:
        return PROOF_UNKNOWN
    for kind in PROOF_PROTECTED:
        if kind in seen:
            return kind
    if all(value == PROOF_FAR for value in seen):
        return PROOF_FAR
    return PROOF_NO_EFFECT


def category_is_cleanable(category):
    """这个类别能不能进「安全候选」（纯函数；只有 far / no_effect 能）。"""
    return category in (PROOF_FAR, PROOF_NO_EFFECT)


def snapshot_text(pairs):
    """一颗刀具的宿主顶点快照对比结果文本（纯函数）：一致 / 不同 / 未测。"""
    proved = [pair for pair in (pairs or ()) if pair.get("proved")]
    if not proved:
        return SNAPSHOT_UNTESTED
    if all(pair.get("identical") for pair in proved):
        return SNAPSHOT_SAME
    return SNAPSHOT_DIFF


def proof_counts(pairs):
    """按类别统计证明对数（纯函数）。"""
    counts = {"pairs": 0, "proved": 0, "restored": 0,
              PROOF_FAR: 0, PROOF_NO_EFFECT: 0, PROOF_AFFECTS: 0,
              PROOF_ENCLOSES: 0, PROOF_UNKNOWN: 0}
    for pair in pairs or ():
        counts["pairs"] += 1
        if pair.get("proved"):
            counts["proved"] += 1
        if pair.get("restored"):
            counts["restored"] += 1
        kind = pair.get("category") or PROOF_UNKNOWN
        if kind in counts:
            counts[kind] += 1
    return counts


def cutter_proof_reason(category, pairs):
    """一颗刀具的证明原因（纯函数，面板 / 报告共用一段文字）。"""
    group = list(pairs or ())
    if category == PROOF_FAR:
        spans = [float(pair.get("distance") or 0.0) for pair in group]
        return "全部 {} 个宿主都实测无影响，且包围盒不相交（最近距离 {:.3f}）".format(
            len(group), min(spans) if spans else 0.0)
    if category == PROOF_NO_EFFECT:
        return ("全部 {} 个宿主都实测无影响（启用 / 禁用这些布尔修改器的宿主顶点快照"
                "完全一致），包围盒相交但没作用在宿主表面".format(len(group)))
    if category == PROOF_AFFECTS:
        bad = [pair for pair in group if pair.get("category") == PROOF_AFFECTS]
        detail = "；".join("宿主 {} {}".format(pair.get("host"), pair.get("reason") or "不同")
                          for pair in bad[:3])
        return "有宿主被真实影响，绝不清理：{}".format(detail or "-")
    if category == PROOF_ENCLOSES:
        bad = [pair for pair in group if pair.get("category") == PROOF_ENCLOSES]
        names = ", ".join(str(pair.get("host")) for pair in bad[:4]) or "-"
        return "刀具包围盒完全包住宿主（{}）：difference 会把宿主整个吃掉，危险，只报告不清理".format(
            names)
    unknown = [pair for pair in group if not pair.get("proved")]
    detail = "；".join(str(pair.get("reason") or "未证明") for pair in unknown[:3])
    return "没能证明无影响（{}），一律不清理".format(detail or "未证明")


def _proof_pair_block(pair, index):
    """报告里一个（刀具, 宿主）对的行块（纯函数）。"""
    return [
        "  [{}] 刀具 {} <- 宿主 {}".format(
            index, pair.get("cutter") or "?", pair.get("host") or "?"),
        "      类别      : {} - {}".format(pair.get("category") or PROOF_UNKNOWN,
                                          PROOF_LABELS.get(pair.get("category") or "", "")),
        "      引用修改器: {}".format(", ".join(pair.get("modifiers") or ()) or "-"),
        "      包围盒关系: {}   到宿主距离: {}".format(
            pair.get("relation") or "?", format_number(pair.get("distance") or 0.0)),
        "      顶点快照  : 禁用时 {} 个顶点 / {} 面（{}）".format(
            pair.get("before_count") or 0, pair.get("before_polygons") or 0,
            pair.get("before_digest") or "-"),
        "                  启用时 {} 个顶点 / {} 面（{}）".format(
            pair.get("after_count") or 0, pair.get("after_polygons") or 0,
            pair.get("after_digest") or "-"),
        "      对比结论  : {}（最大偏差 {}）".format(
            snapshot_text([pair]), format_number(pair.get("max_delta") or 0.0)),
        "      证明说明  : {}".format(pair.get("reason") or "-"),
        "      修改器还原: {}".format("已还原" if pair.get("restored") else "未验证 / 未还原"),
    ]


def merge_proof_into_result(result, proof):
    """把无影响证明并进扫描结果（纯函数）。

    * 证明为 ``far`` / ``no_effect`` 的刀具**并入候选**（和 A 档一起删）；
    * 每颗被证明的刀具在异常表里**一定有一行**（原本不是异常也补一行），
      否则预览的同一张表里看不到它的类别与快照结论；
    * 其它类别（``affects`` / ``encloses`` / ``unknown``）只加类别与原因，
      **不进候选**、不可勾选、绝不删除。
    """
    result = result if result is not None else {}
    proof = dict(proof or {})
    pairs = list(proof.get("pairs") or ())
    cutters = list(proof.get("cutters") or ())
    anomalies = list(result.get("anomalies") or ())
    by_name = {}
    for item in anomalies:
        by_name[item.get("name")] = item
    by_cutter = {}
    for row in cutters:
        if row.get("cutter"):
            by_cutter[row["cutter"]] = row

    for name in sorted(by_cutter):
        row = by_cutter[name]
        item = by_name.get(name)
        info = row.get("info") or {}
        if item is None:
            item = {
                "name": name,
                "status": STATUS_BOOLEAN,
                "status_label": STATUS_LABELS.get(STATUS_BOOLEAN, "B"),
                "suggestion": STATUS_SUGGESTIONS.get(STATUS_BOOLEAN, ""),
                "collections": list(info.get("collections") or ()),
                "loc": info.get("loc") or (0.0, 0.0, 0.0),
                "size": info.get("size") or (0.0, 0.0, 0.0),
                "hidden": bool(info.get("hidden")),
                "wire": bool(info.get("wire")),
                "display": info.get("display") or "",
                "reference_count": int(info.get("reference_count") or 0),
                "hosts": list(row.get("hosts") or ()),
                "reasons": [],
                "cluster": info.get("cluster") or ROOT_CLUSTER_KEY,
                "size_max": max([float(value) for value in (info.get("size") or (0.0,))] or [0.0]),
                "listed": True,
            }
            anomalies.append(item)
            by_name[name] = item
        item["category"] = row.get("category") or PROOF_UNKNOWN
        item["category_label"] = PROOF_LABELS.get(row.get("category") or "", "")
        item["snapshot"] = row.get("snapshot") or SNAPSHOT_UNTESTED
        item["proof_hosts"] = list(row.get("hosts") or ())
        item["proof_distance"] = float(row.get("distance") or 0.0)
        item["proof_reason"] = row.get("reason") or ""
        item["proof_modifiers"] = list(row.get("modifiers") or ())
        if row.get("cleanable"):
            item["listed"] = True
            reason = "已证明对宿主无影响（{}）".format(
                PROOF_LABELS.get(row.get("category") or "", row.get("category") or ""))
            reasons = list(item.get("reasons") or ())
            if reason not in reasons:
                reasons.insert(0, reason)
            item["reasons"] = reasons

    candidates = list(result.get("candidates") or ())
    added = [name for name in sorted(by_cutter)
             if by_cutter[name].get("cleanable") and name not in candidates]
    result["candidates"] = candidates + added
    result["anomalies"] = anomalies
    result["proof"] = proof

    counts = proof_counts(pairs)
    counts["cutters"] = len(cutters)
    counts["candidates"] = len(added)
    proof["counts"] = counts
    counters = dict(result.get("counters") or {})
    counters["anomalies"] = len(anomalies)
    counters["candidates"] = len(result["candidates"])
    counters["ineffective_candidates"] = len(added)
    counters["proof_pairs"] = counts["pairs"]
    counters["proof_proved"] = counts["proved"]
    counters["proof_far"] = counts[PROOF_FAR]
    counters["proof_no_effect"] = counts[PROOF_NO_EFFECT]
    counters["proof_affects"] = counts[PROOF_AFFECTS]
    counters["proof_encloses"] = counts[PROOF_ENCLOSES]
    counters["proof_unknown"] = counts[PROOF_UNKNOWN]
    result["counters"] = counters
    return result


def proof_report_sections(result):
    """2.27.0 新增的四节（纯函数，行列表）。"""
    result = result or {}
    proof = result.get("proof") or {}
    pairs = list(proof.get("pairs") or ())
    cutters = list(proof.get("cutters") or ())
    counts = proof.get("counts") or proof_counts(pairs)
    lines = []

    lines.append("--- 十四、无效刀具无影响证明：类别统计 ---")
    if not pairs:
        lines.append("  （本次没有对任何被布尔引用的刀具做无影响证明）")
    else:
        lines.append("  判据        : 宿主上引用这颗刀具的全部布尔修改器「启用 vs 禁用」时，"
                     "宿主求值网格的顶点数 / 逐项坐标（容差 {:g}）/ 面数必须完全一致".format(
                         PROOF_TOLERANCE))
        lines.append("  证明对数    : {}（上限 {} 对，超出的标 unknown 且不清理）".format(
            counts.get("pairs", 0), proof.get("limit", PROOF_PAIR_LIMIT)))
        lines.append("  已证明      : {} 对；修改器状态已还原 {} 对".format(
            counts.get("proved", 0), counts.get("restored", 0)))
        lines.append("  far         : {} 对（无影响 + 包围盒不相交 = 飞离宿主）".format(
            counts.get(PROOF_FAR, 0)))
        lines.append("  no_effect   : {} 对（无影响 + 包围盒相交 = 没作用在表面）".format(
            counts.get(PROOF_NO_EFFECT, 0)))
        lines.append("  affects     : {} 对（有影响，一律不清理）".format(
            counts.get(PROOF_AFFECTS, 0)))
        lines.append("  encloses    : {} 对（包住宿主，危险，一律不清理）".format(
            counts.get(PROOF_ENCLOSES, 0)))
        lines.append("  unknown     : {} 对（没证明完，一律不清理）".format(
            counts.get(PROOF_UNKNOWN, 0)))
        lines.append("  并入安全候选: {} 颗刀具".format(counts.get("candidates", 0)))
        if proof.get("elapsed"):
            lines.append("  证明耗时    : {:.3f} 秒".format(float(proof.get("elapsed") or 0.0)))
        if proof.get("skipped_pairs"):
            lines.append("  没证明的对  : {}（超过本次上限，未证明 = 不清理）".format(
                proof.get("skipped_pairs")))
        if proof.get("restored") is False:
            lines.append("  [注意] 有修改器的 show_viewport 没能还原，请检查场景！")
    lines.append("")

    lines.append("--- 十五、逐刀具证明结果 ---")
    if not cutters:
        lines.append("  （无）")
    index = 0
    for row in cutters:
        lines.append("  刀具 {}  类别 {}  候选 {}".format(
            row.get("cutter") or "?", row.get("category") or PROOF_UNKNOWN,
            "是" if row.get("cleanable") else "否"))
        lines.append("        宿主: {}".format(", ".join(row.get("hosts") or ()) or "-"))
        lines.append("        引用修改器: {}".format(
            ", ".join(row.get("modifiers") or ()) or "-"))
        lines.append("        到宿主最近距离: {}".format(
            format_number(row.get("distance") or 0.0)))
        lines.append("        结论: {}".format(row.get("reason") or "-"))
        for pair in row.get("pairs") or ():
            index += 1
            lines.extend(_proof_pair_block(pair, index))
        lines.append("")
    lines.append("")

    lines.append("--- 十六、宿主顶点快照对比（删除前后）---")
    check = (result or {}).get("host_check") or {}
    hosts = check.get("hosts") or {}
    if not hosts:
        lines.append("  （本次没有删除无效刀具，或没有可对比的宿主）")
    for name in sorted(hosts):
        entry = hosts[name]
        lines.append("  宿主 {}: 顶点快照 {}".format(
            name, SNAPSHOT_SAME if entry.get("identical") else SNAPSHOT_DIFF))
        lines.append("        删除前 {} 个顶点 / {} 面（{}）".format(
            entry.get("before_count") or 0, entry.get("before_polygons") or 0,
            entry.get("before_digest") or "-"))
        lines.append("        删除后 {} 个顶点 / {} 面（{}）".format(
            entry.get("after_count") or 0, entry.get("after_polygons") or 0,
            entry.get("after_digest") or "-"))
        lines.append("        对比: {}".format(entry.get("reason") or "-"))
    if hosts:
        lines.append("  结论: {}".format(
            "全部宿主删除前后顶点快照完全一致（没有烘焙、宿主网格一个顶点都没变）"
            if check.get("all_identical") else
            "[注意] 有宿主删除前后不一致，请立刻 Ctrl+Z 并保留现场"))
    lines.append("")

    lines.append("--- 十七、已删除的无效刀具（本次）---")
    deleted = [item for item in (result.get("deleted") or ())
               if item.get("kind") == "ineffective"]
    if not deleted:
        lines.append("  （本次没有删除被证明无效的刀具）")
    for item in deleted:
        lines.append("  {}  类别 {}  宿主 {}  坐标 {}".format(
            item.get("name") or "?", item.get("category") or "-",
            ", ".join(item.get("hosts") or ()) or "-",
            format_vector(item.get("loc") or (0.0, 0.0, 0.0))))
    lines.append("  说明: 宿主上的布尔修改器原样保留（不应用、不改宿主网格）；"
                 "刀具删掉后这些修改器会变成空布尔，下次扫描会落到 D 档只报告。")
    lines.append("")
    return lines


# ------------------------------------------------------------- 纯函数层结束


# ----------------------------------------------------------------- 状态缓存

#: 最近一次扫描结果（面板与预览弹窗都从这里读）
LAST_SCAN = {}

#: 预览里被用户取消勾选的候选（预览弹窗的勾选框写这里）
EXCLUDED = set()


def name_keywords(name):
    """名字是否含刀具 / 布尔特征（纯函数之外的小工具，仍不碰 bpy）。"""
    text = (name or "").lower()
    return any(token in text for token in STRAY_NAME_KEYWORDS)


# --------------------------------------------------------------- bpy 适配层


def _object_record(obj, in_view_layer):
    """把一个 bpy 物体摊平成普通 dict（适配层）。"""
    name = getattr(obj, "name", "") or "?"
    try:
        matrix = tuple(float(value) for row in obj.matrix_world for value in row)
    except Exception:
        matrix = matrix_identity()
    kind = getattr(obj, "type", "?")
    if kind in GEOMETRY_TYPES:
        center, size = _bbox_center_size(obj, matrix)
    else:
        center = (matrix[3], matrix[7], matrix[11])
        size = (0.0, 0.0, 0.0)
    hidden = False
    try:
        if in_view_layer:
            hidden = bool(obj.hide_get())
    except Exception:
        hidden = False
    hidden = bool(hidden or getattr(obj, "hide_viewport", False))
    try:
        collections = [item.name for item in obj.users_collection]
    except Exception:
        collections = []
    try:
        data_users = int(getattr(getattr(obj, "data", None), "users", 0) or 0)
    except Exception:
        data_users = 0
    instance_collection = None
    if kind == 'EMPTY':
        try:
            if obj.instance_collection is not None:
                instance_collection = obj.instance_collection.name
        except Exception:
            instance_collection = None
    return {
        "name": name,
        "type": kind,
        "hidden": hidden,
        "wire": getattr(obj, "display_type", "") == 'WIRE',
        "display": getattr(obj, "display_type", "") or "",
        "matrix": matrix,
        "center": center,
        "size": size,
        "collections": collections,
        "children": [item.name for item in getattr(obj, "children", ()) or ()],
        "parent": getattr(getattr(obj, "parent", None), "name", None),
        "data_users": data_users,
        "library": getattr(obj, "library", None) is not None,
        "instance_collection": instance_collection,
        "name_match": name_keywords(name),
        "instances": [],
    }


def _bbox_center_size(obj, matrix):
    """世界坐标下的包围盒中心与尺寸（适配层）。

    优先用 ``obj.bound_box``（真实场景里它总是有效的）。刚用 ``bpy.data`` 建出来、
    还没走过求值的物体 ``bound_box`` 会是全零，这时退化成拿顶点坐标算一遍
    （只在顶点数不多时做，避免在大网格上把扫描拖慢）。
    """
    corners = []
    try:
        corners = [tuple(corner) for corner in obj.bound_box]
    except Exception:
        corners = []
    if not corners or all(all(abs(value) < 1e-9 for value in corner) for corner in corners):
        corners = _vertex_corners(obj)
    if not corners:
        return (matrix[3], matrix[7], matrix[11]), (0.0, 0.0, 0.0)
    xs = []
    ys = []
    zs = []
    for corner in corners:
        point = point_apply(matrix, corner)
        xs.append(point[0])
        ys.append(point[1])
        zs.append(point[2])
    return (
        ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0, (min(zs) + max(zs)) / 2.0),
        (max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)),
    )


def _vertex_corners(obj, limit=4096):
    """退化时用顶点坐标拼一个局部包围盒的 8 个角（只在顶点不多时做）。"""
    vertices = getattr(getattr(obj, "data", None), "vertices", None)
    if vertices is None:
        return []
    try:
        count = len(vertices)
    except Exception:
        return []
    if count == 0 or count > limit:
        return []
    xs = []
    ys = []
    zs = []
    for vertex in vertices:
        co = vertex.co
        xs.append(co[0])
        ys.append(co[1])
        zs.append(co[2])
    low = (min(xs), min(ys), min(zs))
    high = (max(xs), max(ys), max(zs))
    return [(x, y, z) for x in (low[0], high[0])
            for y in (low[1], high[1]) for z in (low[2], high[2])]


def collect_scene(context=None):
    """把整个场景摊平成普通数据结构（适配层，只读）。"""
    context = context or bpy.context
    in_view_layer = set()
    try:
        in_view_layer = set(obj.name for obj in context.view_layer.objects if obj)
    except Exception:
        in_view_layer = set()

    records = {}
    for obj in list(bpy.data.objects):
        record = _object_record(obj, obj.name in in_view_layer)
        records[record["name"]] = record

    # 集合树（含场景根集合）
    collections = {}
    children_of = {}
    for collection in list(bpy.data.collections):
        collections[collection.name] = {
            "objects": [obj.name for obj in collection.objects],
            "children": [item.name for item in collection.children],
            "parent": None,
        }
        for item in collection.children:
            children_of.setdefault(item.name, collection.name)
    for name in collections:
        collections[name]["parent"] = children_of.get(name)
    try:
        master = context.scene.collection
    except Exception:
        master = None
    if master is not None and master.name not in collections:
        collections[master.name] = {
            "objects": [obj.name for obj in master.objects],
            "children": [item.name for item in master.children],
            "parent": None,
        }

    # 实例空物体 -> 源集合
    instances = {}
    for name, record in records.items():
        if record["instance_collection"]:
            instances[name] = record["instance_collection"]
    for empty_name, collection_name in instances.items():
        record = records.get(empty_name)
        collection = collections.get(collection_name)
        if record is None or collection is None:
            continue
        for member in subtree_objects(collections, collection_name):
            member_record = records.get(member)
            if member_record is not None:
                member_record["instances"].append(empty_name)

    # 布尔修改器（一次遍历，同时覆盖 OBJECT 与 COLLECTION 两种操作数）
    modifier_rows = []
    for obj in list(bpy.data.objects):
        for modifier in getattr(obj, "modifiers", ()) or ():
            if getattr(modifier, "type", "") != 'BOOLEAN':
                continue
            operand_type = getattr(modifier, "operand_type", 'OBJECT')
            target = None
            collection_objects = []
            if operand_type == 'COLLECTION':
                collection = getattr(modifier, "collection", None)
                if collection is not None:
                    collection_objects = [item.name for item in collection.objects]
            else:
                single = getattr(modifier, "object", None)
                target = single.name if single is not None else None
            modifier_rows.append({
                "host": obj.name,
                "modifier": getattr(modifier, "name", "?"),
                "operation": getattr(modifier, "operation", "?"),
                "operand_type": operand_type,
                "object": target,
                "collection_objects": collection_objects,
            })

    return {
        "records": records,
        "collections": collections,
        "instances": instances,
        "modifier_rows": modifier_rows,
    }


def scan(context=None, prove_ineffective=False):
    """扫描整场并缓存结果（只读，不修改场景）。

    ``prove_ineffective=True`` 时（「扫描并清理游离体块」按钮走这条）：在 A–E 判定
    之后**额外**对全部 B 档（被布尔引用的刀具）做无影响证明，并把证明为
    ``far`` / ``no_effect`` 的刀具**并入同一次清理的候选**（2.27.0）。

    默认 ``False``：纯扫描（2.25.0 的行为，也是 2.26.0「应用宿主布尔」那条流程和
    回归用例用的路径），一个修改器都不碰。
    """
    context = context or bpy.context
    started = time.time()
    snapshot = collect_scene(context)
    elapsed = time.time() - started
    linked = len([1 for record in snapshot["records"].values() if record["library"]])
    meta = {
        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "blender": bpy.app.version_string,
        "addon": getattr(_module_version(), "version_text", ""),
        "filepath": bpy.data.filepath or "",
        "linked": linked,
    }
    result = analyze(snapshot["records"], snapshot["collections"],
                     snapshot["instances"], snapshot["modifier_rows"],
                     elapsed=elapsed, meta=meta)
    result["scan_seconds"] = elapsed
    if prove_ineffective:
        proof = prove_ineffective_cutters(context, result)
        merge_proof_into_result(result, proof)
        result["prove_seconds"] = float(proof.get("elapsed") or 0.0)
    LAST_SCAN.clear()
    LAST_SCAN.update(result)
    EXCLUDED.clear()
    return result


def _module_version():
    """插件版本文本（给报告抬头用）。"""
    try:
        from . import bl_info
        parts = bl_info.get("version") or ()
        _module_version.version_text = ".".join(str(part) for part in parts)
    except Exception:
        _module_version.version_text = ""
    return _module_version


_module_version.version_text = ""


def report_directory():
    """报告落点：``<.blend 所在目录>/redkolab_reports``（不存在就建）。

    文件没保存时落 ``%TEMP%/redkolab_reports``。2.26.0 起报告**不再直接写在
    .blend 所在文件夹里** —— 用户反馈「放 blender 文件那个文件夹里全是报告文件」。
    返回 ``(目录, 说明)``；目录建不出来时目录为空串，调用方必须中止。
    """
    folder = ""
    note = ""
    path = bpy.data.filepath
    if path:
        candidate = os.path.dirname(os.path.abspath(path))
        if candidate and os.path.isdir(candidate):
            folder = os.path.join(candidate, REPORT_SUBDIR)
    if not folder:
        import tempfile
        folder = os.path.join(tempfile.gettempdir(), REPORT_SUBDIR)
        note = "当前文件未保存，报告写到临时目录的 {} 子目录".format(REPORT_SUBDIR)
    try:
        if not os.path.isdir(folder):
            os.makedirs(folder)
    except Exception as error:
        return "", "报告目录建不出来：{}（{}）".format(folder, error)
    return folder, note


def rotate_report_files(folder, keep=REPORT_KEEP_LIMIT):
    """删掉超出保留份数的旧报告，返回 ``(删除数量, 问题列表)``。

    两条硬校验（对应 Junction / 路径判据）：

    1. 文件名必须**严格**匹配 :data:`REPORT_NAME_PATTERN`
       （:func:`report_name_matches`），``latest.txt`` 与用户的任何文件都不在里面；
    2. 删除前核对**绝对路径的父目录**确实等于 ``folder`` —— 路径被判到别处就跳过。
    """
    folder_abs = os.path.abspath(folder)
    entries = []
    problems = []
    try:
        names = os.listdir(folder_abs)
    except OSError as error:
        return 0, ["列不出报告目录：{}".format(error)]
    for name in names:
        if not report_name_matches(name):
            continue
        full = os.path.join(folder_abs, name)
        if os.path.dirname(os.path.abspath(full)) != folder_abs:
            problems.append("跳过 {}：路径不在报告目录内".format(name))
            continue
        if not os.path.isfile(full):
            continue
        try:
            entries.append((name, os.path.getmtime(full)))
        except OSError:
            continue
    removed = 0
    for name in rotate_reports(entries, keep):
        full = os.path.join(folder_abs, name)
        if os.path.dirname(os.path.abspath(full)) != folder_abs:
            problems.append("跳过 {}：路径不在报告目录内".format(name))
            continue
        try:
            os.remove(full)
            removed += 1
        except OSError as error:
            problems.append("{} 删不掉：{}".format(name, error))
    return removed, problems


def write_report(result, title="扫描报告", extra=None):
    """把报告写成 UTF-8 文本，返回 ``(路径, 说明)``。

    落点见 :func:`report_directory`（``redkolab_reports`` 子目录）。写完顺手：

    * 覆盖一份固定名 ``latest.txt``（方便用户直接开最新一份）；
    * 轮转，只留最近 :data:`REPORT_KEEP_LIMIT` 份，
      **只删**严格匹配 :data:`REPORT_NAME_PATTERN` 的文件（见 :func:`rotate_report_files`）。
    """
    folder, note = report_directory()
    if not folder:
        raise RuntimeError(note or "报告目录不可用")
    name = unique_report_name(
        lambda candidate: os.path.exists(os.path.join(folder, candidate)))
    target = os.path.join(folder, name)
    extra_lines = list(extra or ())
    extra_lines.append("报告文件    : {}".format(target))
    extra_lines.append("报告目录    : {}（只保留最近 {} 份，最新一份另存 {}）".format(
        folder, REPORT_KEEP_LIMIT, REPORT_LATEST_NAME))
    lines = report_lines(result, title=title, extra=extra_lines)
    body = "\n".join(lines) + "\n"
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(body)
    latest = os.path.join(folder, REPORT_LATEST_NAME)
    try:
        with open(latest, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(body)
    except Exception as error:
        note = "{}；最新一份的固定名副本写失败：{}".format(note, error) if note else \
            "最新一份的固定名副本写失败：{}".format(error)
    removed, problems = rotate_report_files(folder)
    if removed:
        note = "{}；轮转清理了 {} 份旧报告".format(note, removed) if note else \
            "轮转清理了 {} 份旧报告".format(removed)
    for problem in problems[:3]:
        note = "{}；{}".format(note, problem) if note else problem
    return target, note


# --------------------------------------------------------------------- 算符


def _preview_summary(result):
    """弹窗 / 面板共用的一行摘要。"""
    counters = preview_counters(result)
    return ("对象 {} 异常 {} 候选 {} 布尔保护 {} 需人工 {} 无法归属 {}".format(
        counters["total"], counters["anomalies"], counters["candidates"],
        counters["protected"], counters["manual"], counters["unknown"]))


class HHZ_OT_locate_stray_block(bpy.types.Operator):
    """定位一个异常体块：选中它并用 view3d.view_selected 框住。

    会**改当前选择**（取消其它选择、选中这一个），这一点在面板与预览里都写明了。
    """

    bl_idname = "hhz.locate_stray_block"
    bl_label = "定位"
    bl_description = "选中这个对象并让 3D 视口框住它（会改变当前选择）"
    bl_options = {'REGISTER', 'UNDO'}

    name: StringProperty(name="对象名", default="")

    def execute(self, context):
        target = bpy.data.objects.get(self.name)
        if target is None:
            self.report({'WARNING'}, "找不到对象「{}」（可能已被删除）".format(self.name))
            return {'CANCELLED'}
        try:
            for obj in list(getattr(context, "selected_objects", ()) or ()):
                obj.select_set(False)
        except Exception:
            pass
        try:
            target.hide_set(False)
        except Exception:
            pass
        try:
            target.select_set(True)
            context.view_layer.objects.active = target
        except Exception as error:
            self.report({'WARNING'}, "选中失败：{}".format(error))
            return {'CANCELLED'}
        area, region = _largest_view3d(context)
        if area is None:
            self.report({'WARNING'}, "已选中「{}」，但当前没有 3D 视口可框选".format(self.name))
            return {'FINISHED'}
        try:
            with context.temp_override(area=area, region=region):
                bpy.ops.view3d.view_selected()
        except Exception as error:
            self.report({'WARNING'}, "已选中「{}」，框选失败：{}".format(self.name, error))
        return {'FINISHED'}


def _largest_view3d(context):
    """找当前窗口里面积最大的 3D 视口 ``(area, region)``。"""
    window_manager = getattr(context, "window_manager", None)
    windows = list(getattr(window_manager, "windows", ()) or ()) if window_manager else []
    window = getattr(context, "window", None)
    if window is not None and window not in windows:
        windows.insert(0, window)
    best = None
    for item in windows:
        screen = getattr(item, "screen", None)
        if screen is None:
            continue
        for area in screen.areas:
            if getattr(area, "type", "") != 'VIEW_3D':
                continue
            region = None
            for candidate in area.regions:
                if getattr(candidate, "type", "") == 'WINDOW':
                    region = candidate
                    break
            size = getattr(area, "width", 0) * getattr(area, "height", 0)
            if best is None or size > best[0]:
                best = (size, area, region)
    if best is None:
        return None, None
    return best[1], best[2]


class HHZ_OT_scan_stray_blocks(bpy.types.Operator):
    """扫描并清理游离体块 + 已证明无效的刀具：先扫描（只读）→ 预览弹窗 → 用户确认后才清理。

    2.27.0 起这个按钮**同时**负责「清理无效刀具（远离宿主 / 未作用在表面）」：
    扫描阶段对全部 B 档（被布尔引用的刀具）做无影响证明，证明为
    ``far`` / ``no_effect`` 的刀具并入**同一份**安全候选。

    预览弹窗是**同一张表**：名称、类别（A 类游离 / far / no_effect / affects /
    encloses / unknown）、宿主顶点快照（一致 / 不同 / 未测）、所属集合、世界坐标、
    包围盒尺寸、隐藏状态、是否 WIRE、被多少布尔修改器引用、宿主名称、到宿主距离、
    判定原因、建议处理方式，外加一个「定位」小按钮。
    **只有 A 档与已证明无效（far / no_effect）的对象可删；affects / encloses /
    unknown 只显示原因、不可勾选、绝不删除。**
    """

    bl_idname = "hhz.scan_stray_blocks"
    bl_label = "扫描并清理游离体块"
    bl_description = (
        "按局部空间聚类扫描游离体块，并对全部 B 档刀具做「无影响证明」"
        "（宿主布尔启用 / 禁用时宿主求值网格的顶点快照必须完全一致）；"
        "证明为 far / no_effect 的刀具并入同一份安全候选（默认只扫描不改场景）。"
        "不烘焙、不改宿主网格；**勾选「执行安全清理」再点确定**才动手"
        "（先另存备份，再删除，可 Ctrl+Z）"
    )
    bl_options = {'REGISTER', 'UNDO'}

    show_preview: BoolProperty(
        name="显示预览",
        description="扫描完成后弹出结果预览",
        default=True,
        options={'HIDDEN'},
    )
    confirmed: BoolProperty(
        name="执行安全清理",
        description=(
            "勾上并点确定才会真的删除安全候选（A 档游离体块 + 已证明对宿主无影响"
            "（far / no_effect）的刀具）。"
            "删除前会自动另存一份独立备份，备份校验通过才动手；"
            "不勾就只是扫描 + 写报告，场景一个字节都不改"
        ),
        default=False,
    )

    def draw(self, context):
        """预览弹窗正文（draw 里绝不能把异常抛给 Blender）。"""
        try:
            layout = self.layout
            result = LAST_SCAN
            if not result:
                layout.label(text="还没有扫描结果，请先点「扫描并清理游离体块」", icon='INFO')
                return
            counters = preview_counters(result)
            box = layout.box()
            box.label(text="扫描对象总数 {}  异常体块 {}  安全候选 {}".format(
                counters["total"], counters["anomalies"], counters["candidates"]))
            box.label(text="被布尔引用 {}  需人工检查 {}  无法确定归属 {}  保留 {}".format(
                counters["protected"], counters["manual"], counters["unknown"],
                counters["retained"]))
            box.label(text="扫描耗时 {:.3f} 秒  空布尔修改器 {} 个（只报告）".format(
                float(result.get("elapsed") or 0.0), counters["empty_boolean"]))
            proof = result.get("proof") or {}
            counts = proof.get("counts") or {}
            if proof:
                box.label(text=(
                    "无效刀具证明：{} 对（far {} / no_effect {} / affects {} / "
                    "encloses {} / unknown {}）".format(
                        counts.get("pairs", 0), counts.get(PROOF_FAR, 0),
                        counts.get(PROOF_NO_EFFECT, 0), counts.get(PROOF_AFFECTS, 0),
                        counts.get(PROOF_ENCLOSES, 0), counts.get(PROOF_UNKNOWN, 0))))
                box.label(text="证明无影响并并入候选 {} 颗刀具；证明耗时 {:.3f} 秒".format(
                    counts.get("candidates", 0), float(proof.get("elapsed") or 0.0)))
            layout.label(text="「定位」会改当前选择：取消其它选择并选中该对象", icon='INFO')
            layout.label(text="被布尔引用的对象不提供删除选项，除非已证明对宿主无影响",
                         icon='LOCKED')
            rows = preview_rows(result)
            for row in rows:
                column = layout.column(align=True)
                head = column.row(align=True)
                head.label(text="[{}] {}".format(row["status"], row["name"]),
                           icon='TRASH' if row["deletable"] else 'LOCKED')
                button = head.operator("hhz.locate_stray_block", text="", icon='VIEWZOOM')
                button.name = row["name"]
                column.label(text="    类别 {}  宿主顶点快照 {}".format(
                    row["category"], row["snapshot"]))
                column.label(text="    集合 {}  坐标 {}  尺寸 {}".format(
                    row["collections"], row["loc"], row["size"]))
                column.label(text="    隐藏 {}  WIRE {}  布尔引用 {} 个  宿主 {}".format(
                    row["hidden"], row["wire"], row["reference_count"], row["hosts"]))
                if row["category"] not in (CATEGORY_STRAY, CATEGORY_NONE):
                    column.label(text="    到宿主距离 {}  证明 {}".format(
                        row["proof_distance"], row["proof_reason"]))
                column.label(text="    原因 {}".format(row["reasons"]))
                column.label(text="    建议 {}".format(row["suggestion"]))
            total = len(result.get("anomalies") or ())
            if total > len(rows):
                layout.label(text="…… 还有 {} 个，完整清单见扫描报告".format(total - len(rows)),
                             icon='INFO')
            layout.separator()
            if counters["candidates"]:
                layout.prop(self, "confirmed")
                layout.label(text="确认后只会删除 {} 个安全候选（A 档游离 + 已证明无效的刀具；先另存备份）".format(
                    counters["candidates"]), icon='CHECKMARK')
            else:
                layout.label(text="本次没有可自动清理的候选，确定只会写入报告", icon='INFO')
        except Exception as error:
            try:
                self.layout.label(text="预览画不出来：{}".format(error), icon='ERROR')
            except Exception:
                pass

    def invoke(self, context, event):
        """点按钮：先扫描 + 无影响证明（只读），再弹预览。"""
        if self.show_preview:
            outcome = _run_scan(context, self, prove=True)
            if outcome is None:
                return {'CANCELLED'}
            return context.window_manager.invoke_props_dialog(self, width=760)
        return self.execute(context)

    def execute(self, context):
        """弹窗点确定 / 面板直接执行：先扫描；勾了「执行安全清理」才真的清理。"""
        result = _run_scan(context, self, prove=True)
        if result is None:
            return {'CANCELLED'}
        counters = preview_counters(result)
        self.report({'INFO'}, "{}；报告：{}".format(
            _preview_summary(result), result.get("report_path") or ""))
        if not counters["candidates"]:
            self.report({'INFO'}, "本次没有可自动清理的候选，场景未修改")
        elif not self.confirmed:
            self.report({'INFO'}, "有 {} 个安全候选；勾选「执行安全清理」并点确定才会删除".format(
                counters["candidates"]))
        else:
            if not perform_cleanup(context, self):
                return {'CANCELLED'}
        try:
            compat.tag_redraw(context)
        except Exception:
            pass
        return {'FINISHED'}


def _run_scan(context, operator, prove=False):
    """扫描 +（可选）无影响证明 + 写报告（面板与算符共用）。

    ``prove=True`` 只给「扫描并清理游离体块」这条流程用：2.27.0 起它把
    「清理无效刀具（远离宿主 / 未作用在表面）」**合并**进来了，扫描阶段就顺手
    对全部 B 档做无影响证明，证明为 ``far`` / ``no_effect`` 的刀具并入候选。
    """
    try:
        result = scan(context, prove_ineffective=bool(prove))
    except Exception as error:
        operator.report({'ERROR'}, "扫描失败：{}".format(error))
        return None
    try:
        path, note = write_report(result, title="扫描报告")
        result["report_path"] = path
        result["report_note"] = note
    except Exception as error:
        result["report_path"] = ""
        result["report_note"] = "报告写入失败：{}".format(error)
        operator.report({'WARNING'}, result["report_note"])
    try:
        compat.tag_redraw(context)
    except Exception:
        pass
    return result


def perform_cleanup(context, operator, prove=True):
    """执行安全清理：先备份、再复查、只删候选。返回是否真的跑完。

    复查分两路（2.27.0）：

    * **A 档游离体块**：重新扫描一遍，只删「预览里是候选、复查里仍然是候选」的；
    * **已证明无效的刀具**：**重新证明一次**（预览可能开着很久，场景可能已变），
      仍然 ``far`` / ``no_effect`` 才删，否则记进「复查挡下」。

    删除前还会把受影响宿主的求值网格快照下来，删完再比一次（``host_check``），
    结论写进报告 —— 这是「删了宿主一个顶点都没变」的运行时证据。

    为什么删除走 ``bpy.data.objects.remove(..., do_unlink=True)`` 而不是
    ``bpy.ops.object.delete``：

    * 后者需要一个「有选中物体 + 正确区域」的上下文，后台 / 非 3D 视口下容易失败，
      失败时还可能只删一半；``bpy.data.objects.remove`` 不依赖任何上下文；
    * 后者会顺手清空选择、触发一次删除事件，可能连带改到别的状态；
    * 撤销能力两者一样：Blender 的撤销是**全局状态快照**，调用它的算符带
      ``'UNDO'``（本算符是 ``{'REGISTER', 'UNDO'}``），Ctrl+Z 能整体回到删除前。
    """
    if not LAST_SCAN:
        operator.report({'ERROR'}, "还没有扫描结果，请先点「扫描并清理游离体块」")
        return False
    if not bpy.data.filepath:
        operator.report({'ERROR'},
                        "当前文件还没保存：请先保存 .blend，再执行清理（备份要写到文件旁边）")
        return False
    result = LAST_SCAN
    previewed = [name for name in candidate_names(result) if name not in EXCLUDED]
    if not previewed:
        operator.report({'INFO'}, "本次没有安全候选，未做任何修改")
        return True

    backup, problem = backup_current_file()
    if not backup:
        operator.report({'ERROR'}, "备份失败，已中止（没有删除任何对象）：{}".format(problem))
        return False

    # 复查：重新扫描一遍（纯空间判定，不证明），只删「预览里是候选、复查里仍然是候选」的 A 档
    try:
        fresh = scan(context)
    except Exception as error:
        operator.report({'ERROR'}, "执行前复查失败，已中止：{}".format(error))
        return False
    fresh_candidates = set(candidate_names(fresh))
    allowed = [name for name in previewed if name in fresh_candidates]
    pending = [name for name in previewed if name not in fresh_candidates]

    # 无效刀具：执行前**重新证明一次**（只证明这次真要删的那几颗）
    proof = None
    by_cutter = {}
    if prove and pending:
        try:
            _snapshot, table, _fresh_result = _fresh_reference_scan(context)
            proof = prove_ineffective_cutters(
                context, {"references": table["references"]}, only_names=pending)
        except Exception as error:
            operator.report({'ERROR'}, "执行前重新证明失败，已中止：{}".format(error))
            return False
        by_cutter = dict((row["cutter"], row)
                         for row in proof.get("cutters") or () if row.get("cutter"))
        allowed = allowed + [name for name in pending
                             if (by_cutter.get(name) or {}).get("cleanable")]
        blocked = [name for name in pending
                   if not (by_cutter.get(name) or {}).get("cleanable")]
    else:
        blocked = pending

    # 删除前：受影响宿主的求值网格快照（删完再比一次，作为「宿主没变」的运行时证据）
    host_names = sorted(set(host
                            for name in allowed
                            for host in ((by_cutter.get(name) or {}).get("hosts") or ())))
    host_before = {}
    for host_name in host_names:
        host = bpy.data.objects.get(host_name)
        if host is None or getattr(host, "type", "") != 'MESH':
            continue
        snapshot = _evaluated_snapshot(host, context)
        if snapshot is not None:
            host_before[host_name] = snapshot

    details = []
    deleted = []
    for name in allowed:
        obj = bpy.data.objects.get(name)
        if obj is None:
            continue
        row = by_cutter.get(name) or {}
        entry = _anomaly_by_name(fresh, name)
        if entry is None:
            entry = _anomaly_by_name(result, name)
        details.append({
            "name": name,
            "kind": "ineffective" if row else "stray",
            "category": row.get("category") or CATEGORY_STRAY,
            "hosts": list(row.get("hosts") or ()),
            "loc": (entry or {}).get("loc") or (0.0, 0.0, 0.0),
            "collections": (entry or {}).get("collections") or [],
            "reason": ("；".join((entry or {}).get("reasons") or ())
                       or row.get("reason") or ""),
        })
        try:
            bpy.data.objects.remove(obj, do_unlink=True)
            deleted.append(details[-1])
        except Exception as error:
            details[-1]["reason"] = "{}（删除失败：{}）".format(details[-1]["reason"], error)
    still_there = [item["name"] for item in details
                   if bpy.data.objects.get(item["name"]) is not None]

    # 删除后：再取一次宿主求值网格快照，逐顶点比一遍
    host_check = {"hosts": {}, "all_identical": bool(host_before)}
    try:
        (context or bpy.context).evaluated_depsgraph_get().update()
    except Exception:
        pass
    for host_name, snapshot in host_before.items():
        host = bpy.data.objects.get(host_name)
        after = _evaluated_snapshot(host, context)
        if after is None:
            host_check["hosts"][host_name] = {
                "identical": False, "before_count": len(snapshot.get("points") or ()),
                "after_count": 0, "before_polygons": snapshot.get("polygons") or 0,
                "after_polygons": 0, "before_digest": vertex_digest(snapshot.get("points")),
                "after_digest": "", "reason": "删除后取不到宿主求值网格"}
            host_check["all_identical"] = False
            continue
        comparison = compare_snapshots(snapshot, after)
        host_check["hosts"][host_name] = comparison
        if not comparison.get("identical"):
            host_check["all_identical"] = False
    if not host_before:
        host_check["all_identical"] = True

    result["deleted"] = deleted
    result["backup"] = backup
    if proof is not None:
        result["proof"] = proof
        result["recheck_proof"] = {
            "pairs": proof.get("pairs") or (),
            "cutters": proof.get("cutters") or (),
            "counts": proof.get("counts") or {},
            "limit": proof.get("limit"),
            "elapsed": proof.get("elapsed"),
            "restored": proof.get("restored"),
            "skipped_pairs": proof.get("skipped_pairs"),
            "rechecked_names": list(pending),
        }
    result["host_check"] = host_check
    result["outcome"] = "已删除 {} 个候选（A 档游离 {} 个 / 已证明无效的刀具 {} 个）".format(
        len(deleted),
        len([item for item in deleted if item.get("kind") != "ineffective"]),
        len([item for item in deleted if item.get("kind") == "ineffective"]))
    extra = cleanup_lines(deleted, blocked, backup, blocked)
    extra.append("删除后仍存在 {} 个（失败）".format(len(still_there)))
    if host_check["hosts"]:
        extra.append("删除前后宿主顶点快照: {}".format(
            "全部一致" if host_check["all_identical"] else "[注意] 有不一致，请立刻 Ctrl+Z"))
    try:
        path, note = write_report(result, title="清理报告", extra=extra)
        result["report_path"] = path
    except Exception as error:
        operator.report({'WARNING'}, "清理报告写入失败：{}".format(error))
    for item in details:
        if item["name"] not in still_there:
            print("[场景维护] 已删除 {}".format(item["name"]))
    operator.report({'INFO'}, "已删除 {} 个，备份 {}{}".format(
        len(deleted), backup,
        ("；复查挡下 {}".format(len(blocked))) if blocked else ""))
    if host_check["hosts"]:
        if host_check["all_identical"]:
            operator.report({'INFO'},
                            "删除前后 {} 个宿主的顶点快照完全一致（没有烘焙、没有改宿主网格）".format(
                                len(host_check["hosts"])))
        else:
            operator.report({'WARNING'},
                            "有宿主的顶点快照在删除后变了，请立刻 Ctrl+Z 并保留现场")
    return True


def _anomaly_by_name(result, name):
    """从扫描结果里取某个物体的异常条目。"""
    for item in (result or {}).get("anomalies") or ():
        if item["name"] == name:
            return item
    return None


def backup_current_file():
    """另存一份独立备份，返回 ``(路径, 问题说明)``。

    三条硬性校验：备份路径与源文件**不是同一个物理路径**（Junction 判据）、
    文件真实存在、大小 > 0。任何一条不满足都算备份失败，调用方必须中止。
    """
    source = bpy.data.filepath
    if not source:
        return "", "当前文件未保存"
    source_abs = os.path.abspath(source)
    folder = os.path.dirname(source_abs)
    stem = os.path.splitext(os.path.basename(source_abs))[0]
    stamp = report_stamp()
    target = os.path.join(folder, "{}{}{}.blend".format(stem, BACKUP_SUFFIX, stamp))
    suffix = 1
    while os.path.exists(target):
        target = os.path.join(
            folder, "{}{}{}-{}.blend".format(stem, BACKUP_SUFFIX, stamp, suffix))
        suffix += 1
    if os.path.abspath(target) == source_abs:
        return "", "备份路径与源文件是同一个路径，已中止"
    try:
        bpy.ops.wm.save_as_mainfile(filepath=target, copy=True)
    except Exception as error:
        return "", "另存备份时出错：{}".format(error)
    if not os.path.isfile(target):
        return "", "备份文件不存在"
    if os.path.getsize(target) <= 0:
        return "", "备份文件大小为 0"
    return target, ""


class HHZ_PG_stray_pick(bpy.types.PropertyGroup):
    """预览弹窗里「逐只刀具勾选」的一行状态（2.26.0）。

    为什么要一个属性组 + 算符上的 ``CollectionProperty``：只有这样才能在
    **同一个** ``invoke_props_dialog`` 里逐行画勾选框（顶部普通的
    ``BoolProperty`` 只能有一个全局勾，勾不出「只处理这几颗刀具」）。
    """

    label: StringProperty(name="行标题", default="")
    status: StringProperty(name="档位", default="")
    selected: BoolProperty(
        name="勾选",
        description="勾上才会处理这一行（只有 B 档刀具会画出这个勾选框）",
        default=False,
    )
    cutter_name: StringProperty(name="刀具名", default="")
    host_names: StringProperty(name="宿主", description="多宿主用逗号分隔", default="")
    instance_affected: BoolProperty(name="影响实例", default=False)
    # 下面两个只是展示字段（只读）：需求列的六项之外，少了它们弹窗就得现算一遍
    reason_text: StringProperty(name="原因", default="")
    instance_note: StringProperty(name="实例", default="")


def _alert(layout_row):
    """尽力把这一行画成醒目的红色（4.0 ~ 5.2 都有 UILayout.alert）。"""
    try:
        layout_row.alert = True
    except Exception:
        pass
    return layout_row


def fill_picks(operator, result):
    """把扫描结果灌进算符的 ``CollectionProperty``（适配层，invoke 里调用）。

    B 档行带 ``cutter_name``（可勾选），其它档位 ``cutter_name`` 留空 ——
    弹窗据此决定画不画勾选框，执行侧也据它取名字，两处判据只有这一条。

    返回可以勾选的行数。顺带把「宿主所在集合被实例引用」预先算好写进每一行，
    这样弹窗能在**动手之前**红色点名，而不是等执行完才说。
    """
    picks = getattr(operator, "picks", None)
    if picks is None:
        return 0
    picked_rows = cutter_pick_rows(result)
    host_collections = {}
    for name in sorted(set(host for row in picked_rows for host in row.get("hosts") or ())):
        obj = bpy.data.objects.get(name)
        if obj is None:
            continue
        try:
            host_collections[name] = [item.name for item in obj.users_collection]
        except Exception:
            host_collections[name] = []
    impact = instance_impact(host_collections, (result or {}).get("branches") or ())
    try:
        picks.clear()
    except Exception:
        pass
    selectable = 0
    for row in picked_rows:
        try:
            item = picks.add()
        except Exception:
            break
        item.label = row["name"]
        item.status = row["status"]
        item.selected = False
        item.cutter_name = row["name"] if row["selectable"] else ""
        item.host_names = row["host_text"]
        item.reason_text = row["reasons"]
        notes = []
        for host in row.get("hosts") or ():
            for hit in impact.get(host) or ():
                notes.append("{} 的集合 {}".format(host, hit["collection"]))
        item.instance_affected = bool(notes)
        item.instance_note = "；".join(notes[:4])
        if row["selectable"]:
            selectable += 1
    return selectable


def picked_cutter_names(operator):
    """取出被勾选的刀具名（适配层；只读算符的 ``CollectionProperty``）。"""
    names = []
    for item in getattr(operator, "picks", ()) or ():
        try:
            if not item.selected:
                continue
            name = item.cutter_name or item.label
        except Exception:
            continue
        if name and name not in names:
            names.append(name)
    return names


def _object_placement(obj):
    """物体的世界坐标与所属集合（适配层，只读）。"""
    try:
        loc = tuple(float(value) for value in obj.matrix_world.translation)
    except Exception:
        loc = (0.0, 0.0, 0.0)
    try:
        collections = [item.name for item in obj.users_collection]
    except Exception:
        collections = []
    return loc, collections


def _fresh_reference_scan(context=None):
    """执行前重新摊平场景并**重建布尔引用表**（只读，不动 ``LAST_SCAN``）。

    预览弹窗可能开着好几分钟，场景早就变了，所以执行阶段拿的必须是
    **当前**这份引用表：这里现场调 :func:`collect_scene` 再走
    :func:`build_reference_table` 重建一次，然后交给 :func:`analyze` 出新判定。
    """
    snapshot = collect_scene(context)
    table = build_reference_table(snapshot["modifier_rows"])
    result = analyze(snapshot["records"], snapshot["collections"],
                     snapshot["instances"], snapshot["modifier_rows"])
    return snapshot, table, result


def _matrix_to_flat(matrix):
    """把 4x4 矩阵（mathutils.Matrix 或 16 元组）摊平成 16 元组（适配层小工具）。"""
    try:
        if len(matrix) == 16:
            return tuple(float(value) for value in matrix)
    except TypeError:
        pass
    return tuple(float(value) for row in matrix for value in row)


def _matrix_is_identity(matrix, tolerance=1e-9):
    """矩阵是不是单位矩阵（适配层小工具）。"""
    try:
        values = _matrix_to_flat(matrix)
    except Exception:
        return True
    if len(values) != 16:
        return True
    for index, value in enumerate(values):
        expected = 1.0 if index in (0, 5, 10, 15) else 0.0
        if abs(value - expected) > tolerance:
            return False
    return True


def _safe_world_matrix(obj, depth=0):
    """物体的世界矩阵（适配层，返回摊平的 16 元组）。

    ``hide_viewport``（在视口中禁用）的物体**不参与依赖图求值**，
    ``matrix_world`` 会停在单位矩阵上（实测 4.0.2 / 5.2.2 都是），
    照它算包围盒就会把隐藏刀具搬到原点。这里退回到 ``matrix_basis``
    （局部变换本身总是有效的），有父级时按父链累乘，深度上限防病态场景。
    """
    try:
        matrix = _matrix_to_flat(obj.matrix_world)
    except Exception:
        matrix = None
    if matrix is not None and not _matrix_is_identity(matrix):
        return matrix
    try:
        basis = _matrix_to_flat(obj.matrix_basis)
    except Exception:
        return matrix if matrix is not None else matrix_identity()
    if _matrix_is_identity(basis):
        return matrix if matrix is not None else matrix_identity()
    parent = getattr(obj, "parent", None)
    if parent is None or depth > 16:
        return basis
    try:
        return matrix_multiply(
            matrix_multiply(_safe_world_matrix(parent, depth + 1),
                            _matrix_to_flat(parent.matrix_parent_inverse)),
            basis)
    except Exception:
        return basis


def _world_box(obj):
    """物体在世界坐标下的 AABB（适配层，只读）；拿不到返回 ``None``。"""
    if obj is None:
        return None
    corners = []
    try:
        corners = [tuple(corner) for corner in obj.bound_box]
    except Exception:
        corners = []
    if not corners or all(all(abs(value) < 1e-12 for value in corner) for corner in corners):
        corners = _vertex_corners(obj)
    if not corners:
        return None
    matrix = _safe_world_matrix(obj)
    xs = []
    ys = []
    zs = []
    for corner in corners:
        point = point_apply(matrix, corner)
        xs.append(point[0])
        ys.append(point[1])
        zs.append(point[2])
    return ((min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs)))


def _evaluated_snapshot(obj, context=None):
    """宿主**求值后**的网格快照 ``{"points": [...], "polygons": 面数}``（适配层，只读）。

    取的是依赖图求值结果（``evaluated_get().to_mesh()``），所以布尔修改器
    开 / 关的差别会如实出现在顶点坐标里；``to_mesh_clear()`` 立刻归还临时网格，
    不在场景里留任何东西。
    """
    if obj is None:
        return None
    try:
        depsgraph = (context or bpy.context).evaluated_depsgraph_get()
    except Exception:
        return None
    try:
        depsgraph.update()
    except Exception:
        pass
    evaluated = None
    mesh = None
    try:
        evaluated = obj.evaluated_get(depsgraph)
        mesh = evaluated.to_mesh()
    except Exception:
        return None
    try:
        points = [tuple(float(value) for value in vertex.co) for vertex in mesh.vertices]
        polygons = len(mesh.polygons)
    except Exception:
        return None
    finally:
        try:
            evaluated.to_mesh_clear()
        except Exception:
            pass
    return {"points": points, "polygons": polygons}


def _modifiers_referencing(host_obj, cutter_name):
    """宿主上引用这颗刀具的**全部**布尔修改器（适配层，只读）。

    同时覆盖 ``operand_type == 'OBJECT'`` 的 ``mod.object`` 与 ``'COLLECTION'``
    的 ``mod.collection.objects``（集合型布尔里的成员也算被引用）。
    """
    found = []
    for modifier in getattr(host_obj, "modifiers", ()) or ():
        if getattr(modifier, "type", "") != 'BOOLEAN':
            continue
        if getattr(modifier, "operand_type", 'OBJECT') == 'COLLECTION':
            collection = getattr(modifier, "collection", None)
            if collection is None:
                continue
            if any(getattr(item, "name", "") == cutter_name
                   for item in getattr(collection, "objects", ()) or ()):
                found.append(modifier)
        else:
            target = getattr(modifier, "object", None)
            if target is not None and getattr(target, "name", "") == cutter_name:
                found.append(modifier)
    return found


def _object_info(obj):
    """刀具的展示信息（适配层，只读），给合并后的预览行用。"""
    if obj is None:
        return {}
    try:
        world = _safe_world_matrix(obj)
        loc = (float(world[3]), float(world[7]), float(world[11]))
    except Exception:
        loc = (0.0, 0.0, 0.0)
    size = (0.0, 0.0, 0.0)
    if getattr(obj, "type", "") in GEOMETRY_TYPES:
        try:
            _center, size = _bbox_center_size(obj, _safe_world_matrix(obj))
        except Exception:
            size = (0.0, 0.0, 0.0)
    try:
        collections = [item.name for item in obj.users_collection]
    except Exception:
        collections = []
    return {
        "loc": loc,
        "size": size,
        "collections": collections,
        "hidden": bool(getattr(obj, "hide_viewport", False)),
        "wire": getattr(obj, "display_type", "") == 'WIRE',
        "display": getattr(obj, "display_type", "") or "",
        "cluster": ROOT_CLUSTER_KEY,
        "reference_count": 0,
    }


def prove_pair(context, cutter_name, host_name):
    """一个（刀具, 宿主）对的**无影响证明**（适配层；只读，但保证还原修改器状态）。

    做法（这也是整个功能的基石）：

    1. 找出宿主上**引用这颗刀具的全部**布尔修改器；
    2. 记下每个修改器 ``show_viewport`` 的原值；
    3. ``try``：全部置 False -> ``depsgraph.update()`` -> 取宿主求值网格快照（禁用态）
       -> 全部恢复 True -> 再取一次（启用态）；
    4. ``finally``：无论成败把 ``show_viewport`` 恢复原值，再刷一次依赖图；
    5. 逐个断言「已还原」（``restored``），并逐顶点比较两份快照。

    返回普通 dict（字段见 :func:`category_of_pair` 的调用方与报告渲染）。
    """
    row = {
        "cutter": cutter_name, "host": host_name, "modifiers": [],
        "proved": False, "identical": None, "restored": None,
        "relation": "overlap", "distance": 0.0,
        "before_count": 0, "after_count": 0,
        "before_polygons": 0, "after_polygons": 0,
        "before_digest": "", "after_digest": "",
        "max_delta": 0.0, "reason": "", "category": PROOF_UNKNOWN,
    }
    cutter = bpy.data.objects.get(cutter_name)
    host = bpy.data.objects.get(host_name)
    if cutter is None:
        row["reason"] = "刀具已不存在（场景已变化）"
        return row
    if host is None:
        row["reason"] = "宿主已不存在（场景已变化）"
        return row
    row["relation"], row["distance"] = aabb_relation(
        _world_box(cutter), _world_box(host))
    if getattr(cutter, "library", None) is not None:
        row["reason"] = "刀具来自库链接，不擅自删"
        return row
    if getattr(host, "library", None) is not None:
        row["reason"] = "宿主来自库链接，不保证能安全求值"
        return row
    if getattr(host, "type", "") != 'MESH':
        row["reason"] = "宿主不是网格（{}），无法比较求值网格".format(
            getattr(host, "type", "?"))
        return row
    modifiers = _modifiers_referencing(host, cutter_name)
    if not modifiers:
        row["reason"] = "宿主上已经没有引用它的布尔修改器（场景已变化）"
        return row
    row["modifiers"] = [getattr(item, "name", "?") for item in modifiers]
    original = [(getattr(item, "name", "?"), bool(item.show_viewport))
                for item in modifiers]
    before = None
    after = None
    try:
        for modifier in modifiers:
            modifier.show_viewport = False
        before = _evaluated_snapshot(host, context)
        for modifier in modifiers:
            modifier.show_viewport = True
        after = _evaluated_snapshot(host, context)
    except Exception as error:
        row["reason"] = "证明过程出错：{}".format(error)
        return row
    finally:
        for (_name, value), modifier in zip(original, modifiers):
            try:
                if bool(modifier.show_viewport) != value:
                    modifier.show_viewport = value
            except Exception:
                pass
        _evaluated_snapshot(host, context)
    restored = []
    for (_name, value), modifier in zip(original, modifiers):
        try:
            restored.append(bool(modifier.show_viewport) == value)
        except Exception:
            restored.append(False)
    row["restored"] = bool(restored) and all(restored)
    if before is None or after is None:
        row["reason"] = "取不到宿主求值网格（可能不是网格或依赖图不可用）"
        return row
    comparison = compare_snapshots(before, after)
    row.update({
        "proved": True,
        "identical": bool(comparison["identical"]),
        "before_count": comparison["before_count"],
        "after_count": comparison["after_count"],
        "before_polygons": comparison["before_polygons"],
        "after_polygons": comparison["after_polygons"],
        "before_digest": comparison["before_digest"],
        "after_digest": comparison["after_digest"],
        "max_delta": comparison["max_delta"],
        "reason": comparison["reason"],
    })
    row["category"] = category_of_pair(row["relation"], row)
    return row


def prove_ineffective_cutters(context=None, result=None, only_names=None):
    """对**全部 B 档**（被布尔引用的刀具）逐个（刀具, 宿主）做无影响证明（适配层）。

    ``only_names`` 只给执行阶段用：预览可能开着很久，执行前只重新证明**这一次
    真要删的那几颗**，而不是把全场景再证明一遍。

    返回 ``{"pairs", "cutters", "counts", "limit", "skipped_pairs", "elapsed",
    "restored"}``，全部是普通数据（可以进报告、可以被纯函数合并）。
    """
    context = context or bpy.context
    result = result or {}
    references = result.get("references") or {}
    wanted = None if only_names is None else set(name for name in only_names if name)
    limit = max(int(PROOF_PAIR_LIMIT), 0)
    started = time.time()

    descriptors = []
    infos = {}
    for cutter_name in sorted(references):
        if wanted is not None and cutter_name not in wanted:
            continue
        cutter = bpy.data.objects.get(cutter_name)
        infos[cutter_name] = _object_info(cutter)
        hosts = sorted(set(entry.get("host") for entry in references[cutter_name] or ()
                           if entry.get("host")))
        for host_name in hosts:
            relation, span = aabb_relation(_world_box(cutter),
                                           _world_box(bpy.data.objects.get(host_name)))
            descriptors.append({"cutter": cutter_name, "host": host_name,
                                "relation": relation, "distance": span})
    # 先证明「包围盒相交」的对（信息价值最高：它们才可能 affects），再证明 far；
    # 排序键完全确定，保证同一场景两次扫描的结论顺序一致。
    descriptors.sort(key=lambda item: (0 if item["relation"] != "far" else 1,
                                       item["host"], item["cutter"]))

    pairs = []
    for index, descriptor in enumerate(descriptors):
        if index >= limit:
            pairs.append({
                "cutter": descriptor["cutter"], "host": descriptor["host"],
                "modifiers": [], "proved": False, "identical": None,
                "restored": None, "relation": descriptor["relation"],
                "distance": descriptor["distance"], "before_count": 0,
                "after_count": 0, "before_polygons": 0, "after_polygons": 0,
                "before_digest": "", "after_digest": "", "max_delta": 0.0,
                "category": PROOF_UNKNOWN,
                "reason": "超过本次证明上限（{} 对）未证明".format(limit),
            })
            continue
        pairs.append(prove_pair(context, descriptor["cutter"], descriptor["host"]))

    grouped = {}
    for pair in pairs:
        grouped.setdefault(pair["cutter"], []).append(pair)
    cutters = []
    for name in sorted(grouped):
        group = grouped[name]
        category = combine_pair_categories([pair.get("category") for pair in group])
        info = infos.get(name) or {}
        info["reference_count"] = len(references.get(name) or ()) or len(group)
        cutters.append({
            "cutter": name,
            "category": category,
            "cleanable": category_is_cleanable(category),
            "hosts": sorted(set(pair.get("host") for pair in group if pair.get("host"))),
            "modifiers": sorted(set(modifier for pair in group
                                    for modifier in (pair.get("modifiers") or ()))),
            "distance": min([float(pair.get("distance") or 0.0) for pair in group] or [0.0]),
            "snapshot": snapshot_text(group),
            "reason": cutter_proof_reason(category, group),
            "pairs": group,
            "info": info,
            "restored": all(pair.get("restored") is not False for pair in group),
        })
    return {
        "pairs": pairs,
        "cutters": cutters,
        "limit": limit,
        "skipped_pairs": max(len(descriptors) - limit, 0),
        "elapsed": time.time() - started,
        "restored": all(pair.get("restored") is not False for pair in pairs),
        "counts": proof_counts(pairs),
    }


def _host_block_reason(host):
    """宿主能不能应用修改器（适配层，只读）：能就返回空串。

    这四条都是**跳过并记录**，不是「想办法绕过去」—— 尤其多用户网格，
    **绝不 Make Local / 单用户化**（那会改到别的物体共用的网格数据）。
    """
    if host is None:
        return "宿主已不存在（场景已变化）"
    if getattr(host, "library", None) is not None:
        return "宿主来自库链接，不擅自改"
    if getattr(host, "type", "") != 'MESH':
        return "宿主不是网格（{}），不擅自改".format(getattr(host, "type", "?"))
    data = getattr(host, "data", None)
    if data is None:
        return "宿主没有网格数据"
    if getattr(data, "shape_keys", None) is not None:
        return "宿主带形态键（Shape Keys），应用会改变形变"
    users = int(getattr(data, "users", 1) or 1)
    if users > 1:
        return "宿主网格数据多用户（{} 个用户），不擅自 Make Local".format(users)
    return ""


def _apply_one_modifier(context, host, modifier_name):
    """在一个宿主上应用一个修改器，返回 ``(成功?, 原因)``（适配层）。"""
    modifier = None
    for item in getattr(host, "modifiers", ()) or ():
        if getattr(item, "name", "") == modifier_name:
            modifier = item
            break
    if modifier is None:
        return False, "宿主上找不到修改器「{}」（可能已经被应用或删除）".format(modifier_name)
    if getattr(modifier, "type", "") != 'BOOLEAN':
        return False, "修改器「{}」已经不是布尔（{}）".format(
            modifier_name, getattr(modifier, "type", "?"))
    try:
        if getattr(context, "mode", 'OBJECT') != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
    except Exception:
        pass
    try:
        with context.temp_override(object=host, active_object=host,
                                   selected_objects=[host],
                                   selected_editable_objects=[host]):
            bpy.ops.object.modifier_apply(modifier=modifier_name)
    except Exception as error:
        return False, "应用失败：{}".format(error)
    for item in getattr(host, "modifiers", ()) or ():
        if getattr(item, "name", "") == modifier_name:
            return False, "应用后修改器仍然存在，按失败处理"
    return True, ""


def perform_boolean_apply(context, operator, picked):
    """应用宿主布尔并删除刀具：备份 → 重建引用表 → 逐宿主应用 → 删刀具。

    两条铁律：

    1. **宿主没应用成功，这颗刀具一律保留** —— 绝不留下「刀具删了、布尔没烘焙」
       的断引用；
    2. 只应用**引用这颗刀具**的那些修改器，宿主身上引用别的刀具的布尔
       **原样保留**。

    返回是否跑完（False = 已经 report 过一次错误，调用方返回 CANCELLED）。
    """
    if not bpy.data.filepath:
        operator.report({'ERROR'},
                        "当前文件还没保存：请先保存 .blend 再执行（备份要写到文件旁边）")
        return False
    names = [name for name in (picked or ()) if name]
    if not names:
        operator.report({'INFO'}, "没有勾选任何刀具，未做任何修改")
        return True
    dirty = bool(getattr(bpy.data, "is_dirty", False))
    if dirty:
        operator.report({'WARNING'},
                        "当前文件有未保存的改动：备份会存下现在这份状态（不改你的原文件）")
    backup, problem = backup_current_file()
    if not backup:
        operator.report({'ERROR'},
                        "备份失败，已中止（没有应用任何修改器、没有删除任何对象）：{}".format(problem))
        return False

    # 执行前**重新扫一遍**：预览可能开着很久，场景早变了，旧结论一律不信
    try:
        snapshot, table, fresh = _fresh_reference_scan(context)
    except Exception as error:
        operator.report({'ERROR'}, "执行前重建引用表失败，已中止：{}".format(error))
        return False
    references = table["references"]
    groups, missing = boolean_apply_groups(references, names)

    # 先记下宿主的集合归属（应用布尔不改变集合，但删除刀具会改动集合成员表）
    host_collections = {}
    for group in groups:
        if group["host"] in host_collections:
            continue
        host_obj = bpy.data.objects.get(group["host"])
        if host_obj is None:
            continue
        try:
            host_collections[group["host"]] = [item.name for item in host_obj.users_collection]
        except Exception:
            host_collections[group["host"]] = []
    impact = instance_impact(host_collections, fresh.get("branches") or ())

    apply_rows = []
    for group in groups:
        host = bpy.data.objects.get(group["host"])
        row = {
            "host": group["host"],
            "modifier": group["modifier"],
            "operation": group["operation"],
            "cutters": list(group["cutters"]),
            "applied": False,
            "reason": "",
            "instances": ["{}（集合 {}, 实例 {} 个）".format(
                group["host"], hit["collection"], len(hit["instances"]))
                for hit in (impact.get(group["host"]) or ())],
        }
        blocked = _host_block_reason(host)
        if blocked:
            row["reason"] = blocked
            apply_rows.append(row)
            continue
        ok, reason = _apply_one_modifier(context, host, group["modifier"])
        row["applied"] = bool(ok)
        row["reason"] = reason
        apply_rows.append(row)

    # 每颗刀具：它的**所有**宿主都应用成功，才允许删
    by_cutter = {}
    for row in apply_rows:
        for name in row["cutters"]:
            by_cutter.setdefault(name, []).append(row)
    deleted = []
    kept = []
    for name in names:
        rows = by_cutter.get(name)
        obj = bpy.data.objects.get(name)
        if obj is None:
            kept.append({"name": name, "loc": (0.0, 0.0, 0.0), "collections": [],
                         "reason": "对象已不存在（场景已变化）"})
            continue
        loc, collections = _object_placement(obj)
        if not rows:
            kept.append({"name": name, "loc": loc, "collections": collections,
                         "reason": "重建后的引用表里没有任何宿主引用它（场景已变化）"})
            continue
        failures = [row for row in rows if not row.get("applied")]
        if failures:
            kept.append({
                "name": name, "loc": loc, "collections": collections,
                "reason": "有宿主没应用成功，刀具保留：{}".format("；".join(
                    "{} 的 {} {}".format(row["host"], row["modifier"],
                                         row.get("reason") or "未应用")
                    for row in failures[:4])),
            })
            continue
        entry = {"name": name, "loc": loc, "collections": collections,
                 "reason": "宿主布尔已全部应用"}
        try:
            bpy.data.objects.remove(obj, do_unlink=True)
            deleted.append(entry)
        except Exception as error:
            entry["reason"] = "删除失败：{}".format(error)
            kept.append(entry)

    summary = apply_summary(apply_rows, deleted, kept)
    result = dict(fresh)
    result["deleted"] = deleted
    result["deleted_cutters"] = deleted
    result["kept_cutters"] = kept
    result["apply_rows"] = apply_rows
    result["instance_impact"] = impact
    result["backup"] = backup
    result["outcome"] = "应用 {} 个修改器 / 删除 {} 个刀具 / 保留 {} 个".format(
        summary["applied"], summary["deleted"], summary["kept"])
    extra = [
        "当前文件有未保存改动: {}".format("是" if dirty else "否"),
        "执行前重建引用表: {} 个布尔修改器 / 被引用 {} 个物体".format(
            table["modifier_count"], table["referenced_count"]),
    ]
    if missing:
        extra.append("勾选后已无宿主的刀具（未删）: {}".format(", ".join(missing[:8])))
    if impact:
        extra.append(instance_warning_lines(impact)[0])
    try:
        path, note = write_report(result, title="应用宿主布尔并删除刀具报告", extra=extra)
        result["report_path"] = path
        result["report_note"] = note
    except Exception as error:
        result["report_path"] = ""
        result["report_note"] = "报告写入失败：{}".format(error)
        operator.report({'WARNING'}, result["report_note"])
    LAST_SCAN.clear()
    LAST_SCAN.update(result)
    for item in deleted:
        print("[场景维护] 已应用宿主布尔并删除刀具 {}".format(item["name"]))
    operator.report({'INFO'}, "应用 {} 个修改器、删除 {} 个刀具、保留 {} 个；备份 {}".format(
        summary["applied"], summary["deleted"], summary["kept"], backup))
    if impact:
        operator.report({'WARNING'}, instance_warning_lines(impact)[0])
    if result.get("report_path"):
        operator.report({'INFO'}, "报告：{}".format(result["report_path"]))
    return True


class HHZ_OT_apply_boolean_and_delete_cutters(bpy.types.Operator):
    """应用宿主布尔并删除刀具（2.26.0）：先烘焙布尔，再删刀具。

    预览弹窗里**逐行勾选** B 档刀具（C / D / E 档只显示原因，不画勾选框），
    勾上「确认」再点确定才会动手：备份 → 重建引用表 → 逐宿主
    ``modifier_apply`` → 全部成功才 ``bpy.data.objects.remove``。
    """

    bl_idname = "hhz.apply_boolean_and_delete_cutters"
    bl_label = "应用宿主布尔并删除刀具"
    bl_description = (
        "把勾选的 B 档刀具的宿主布尔先应用（烘焙进宿主网格），再删掉这些刀具："
        "执行前会重新扫一遍引用表并另存备份；宿主网格数据多用户 / 带形态键 / 不是网格时"
        "跳过并记录原因，只要有宿主没成功，那颗刀具就保留；"
        "被集合实例引用的宿主照常处理，但会醒目点名警告会连带影响哪些实例"
    )
    bl_options = {'REGISTER', 'UNDO'}

    picks: CollectionProperty(type=HHZ_PG_stray_pick)
    confirmed: BoolProperty(
        name="确认应用宿主布尔并删除刀具",
        description=(
            "勾上并点确定才会真的动手：会先另存备份，再应用宿主布尔，最后删除勾选的刀具。"
            "不勾就只是写一份报告，场景一个字节都不改"
        ),
        default=False,
    )

    def draw(self, context):
        """预览弹窗正文（draw 里绝不能把异常抛给 Blender）。"""
        try:
            layout = self.layout
            rows = list(self.picks)
            selectable = [item for item in rows
                          if item.cutter_name and item.status == STATUS_BOOLEAN]
            layout.label(text="只处理 B 档刀具：先应用宿主布尔，再删这颗刀具", icon='INFO')
            layout.label(text="执行前会自动另存备份；算符带 UNDO，可 Ctrl+Z 撤销", icon='INFO')
            warned = [item for item in selectable if item.instance_affected]
            if warned:
                box = layout.box()
                head = _alert(box.row(align=True))
                head.label(text="注意：以下宿主的集合被实例引用，应用布尔会影响所有实例",
                           icon='ERROR')
                for item in warned[:6]:
                    line = _alert(box.row(align=True))
                    line.label(text="    {}  宿主 {}".format(item.label, item.host_names))
                    if item.instance_note:
                        line.label(text="    {}".format(item.instance_note))
                if len(warned) > 6:
                    box.label(text="    还有 {} 个，完整名单在报告里".format(len(warned) - 6))
            if not selectable:
                layout.label(text="本次没有可勾选的 B 档刀具，确定只会写报告", icon='INFO')
            drawn = 0
            for item in rows:
                if drawn >= PREVIEW_ROW_LIMIT:
                    break
                drawn += 1
                column = layout.column(align=True)
                head = column.row(align=True)
                if item.cutter_name and item.status == STATUS_BOOLEAN:
                    head.prop(item, "selected")
                    head.label(text="[{}] {}".format(item.status, item.label), icon='LOCKED')
                    column.label(text="    宿主 {}  影响实例 {}".format(
                        item.host_names, "是" if item.instance_affected else "否"))
                    column.label(text="    原因 {}".format(item.reason_text))
                else:
                    head.label(text="[{}] {}".format(item.status, item.label), icon='INFO')
                    column.label(text="    原因 {}".format(item.reason_text))
            total = len(rows)
            if total > drawn:
                layout.label(text="还有 {} 行没画出来，完整清单见报告".format(total - drawn),
                             icon='INFO')
            layout.separator()
            if selectable:
                layout.prop(self, "confirmed")
                layout.label(text="勾上确认再点确定才会动手：先备份，再应用布尔，最后删刀具",
                             icon='CHECKMARK')
        except Exception as error:
            try:
                self.layout.label(text="预览画不出来：{}".format(error), icon='ERROR')
            except Exception:
                pass

    def invoke(self, context, event):
        """点按钮：先扫描（只读），把 B 档灌进逐行勾选，再弹预览。"""
        result = _run_scan(context, self)
        if result is None:
            return {'CANCELLED'}
        fill_picks(self, result)
        window_manager = getattr(context, "window_manager", None)
        if window_manager is None:
            return self.execute(context)
        return window_manager.invoke_props_dialog(self, width=820)

    def execute(self, context):
        """弹窗点确定：勾了刀具并且勾了确认才会动场景。"""
        picked = picked_cutter_names(self)
        if not picked:
            self.report({'INFO'}, "没有勾选任何 B 档刀具，场景未修改")
            return {'FINISHED'}
        if not self.confirmed:
            self.report({'INFO'},
                        "勾了 {} 颗刀具但没确认：勾上「确认应用宿主布尔并删除刀具」再点确定".format(
                            len(picked)))
            return {'FINISHED'}
        if not perform_boolean_apply(context, self, picked):
            return {'CANCELLED'}
        try:
            compat.tag_redraw(context)
        except Exception:
            pass
        return {'FINISHED'}


class HHZ_PT_stray(bpy.types.Panel):
    """N 面板 ▸ 场景维护：**两个**并列按钮（2.25.0 扫描清理 + 2.26.0 应用布尔并删刀具）。

    2.27.0 把「清理无效刀具（远离宿主 / 未作用在表面）」**并进**第一个按钮，
    面板仍然只有两个按钮（不新增第三个、不新增面板）。

    顶层面板（不用 ``bl_parent_id``）：侧栏 N 面板不保证绘制子面板。
    """

    bl_idname = "HHZ_PT_stray"
    bl_label = "场景维护"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = compat.ADDON_NAME

    @classmethod
    def poll(cls, context):
        return pages.is_active(context, pages.PAGE_MODELING)

    def draw(self, context):
        try:
            layout = self.layout
            buttons = layout.column(align=True)
            buttons.operator("hhz.scan_stray_blocks", icon='VIEWZOOM')
            buttons.label(text="扫描游离体块与被布尔引用的无效刀具；只清理已证明对宿主无影响的对象；不烘焙、不改宿主网格；会先备份")
            buttons.operator("hhz.apply_boolean_and_delete_cutters", icon='TRASH')
            buttons.label(text="只会处理你勾选的 B 档刀具；会先应用宿主布尔再删；会先备份")
            result = LAST_SCAN
            if not result:
                layout.label(text="默认只扫描不改场景", icon='INFO')
                return
            counters = preview_counters(result)
            layout.label(text="上次扫描：对象 {} 异常 {} 候选 {}".format(
                counters["total"], counters["anomalies"], counters["candidates"]),
                icon='INFO')
            layout.label(text="布尔保护 {}  需人工 {}  无法归属 {}".format(
                counters["protected"], counters["manual"], counters["unknown"]),
                icon='INFO')
            counts = (result.get("proof") or {}).get("counts") or {}
            if counts:
                layout.label(text="已证明无效的刀具 {} 颗（far {} / no_effect {}）".format(
                    counts.get("candidates", 0), counts.get(PROOF_FAR, 0),
                    counts.get(PROOF_NO_EFFECT, 0)), icon='CHECKMARK')
            if counters["candidates"]:
                layout.label(text="有 {} 个安全候选：点上面的按钮，在预览里勾选确认".format(
                    counters["candidates"]), icon='CHECKMARK')
            if result.get("report_path"):
                layout.label(text="报告已写入 {}".format(REPORT_SUBDIR), icon='TEXT')
        except Exception as error:
            self.layout.label(text="场景维护面板画不出来：{}".format(error), icon='ERROR')


CLASSES = (
    HHZ_PG_stray_pick,
    HHZ_OT_locate_stray_block,
    HHZ_OT_scan_stray_blocks,
    HHZ_OT_apply_boolean_and_delete_cutters,
    HHZ_PT_stray,
)
