# SPDX-License-Identifier: GPL-3.0-or-later
"""红红子lab 场景维护：一键「清理无用刀具」（2.28.0）

一个**独立模块**：面板「场景维护」只有**一个**按钮「清理无用刀具」。
点一下 = 扫描 → 判定 → **直接删**：没有二次确认弹窗、没有勾选框、没有备份文件；
算符带 ``UNDO``，删错了按 Ctrl+Z 回退。统计不弹窗，只写进状态栏
（``self.report``）、面板里的一行摘要和报告文件。

## 2.28.0 相对 2.27.0 的改动（用户明确要求）

* **去掉备份**：不再调用任何「另存一份」的逻辑，也不再往磁盘上写任何备份 .blend
  （原来那份备份文件名的后缀里有 ``stray-backup`` 字样，现在一个都不产生）；
  报告里不再有备份小节。
* **去掉二次确认**：没有属性对话框、没有确认弹窗、没有勾选框，
  ``execute`` 直接干活；唯一的回退手段是 ``Ctrl+Z``（``bl_options`` 带 ``UNDO``）。
* **一个按钮**：删掉 2.26.0 的「应用宿主布尔并删除刀具」算符、逐行勾选的属性组、
  实例警告文案与对应报告小节；面板「场景维护」只剩「清理无用刀具」。
* **判定规则重写**：不再沿用 2.25.0 的 A 档定义（那套在真值场景上只命中 5 个，
  而历史真值删了 11 个），改成下面两类。

## 判定规则（唯一入口 :func:`useless_verdicts` + :func:`decide_bprime`）

.. code-block::

    A 类（无引用的游离体块）
      1. 没有任何布尔修改器引用它（OBJECT 与 COLLECTION 两种操作数都算引用）
      2. 没有子级、不是库链接对象
      3. 有归属：局部基准成立（不是「无法确定归属」）
      4. 不共享：网格数据单用户、只属于一个集合
      5. 不可见：隐藏（hide_viewport / hide_get）或（WIRE 线框 且 名字像刀具）
      6. 明显偏离所属局部资产：簇内 MAD 异常值 或 整支偏离实例锚点

    B' 类（有引用，但对每个宿主都已被「快照证明」为完全无影响）
      1. 至少被一个布尔修改器引用
      2. 没有子级、不是库链接对象、有归属、不可见（隐藏或 WIRE）
      3. 预筛：与**每一个**宿主 AABB 都不相交，且到每个宿主的距离都
         > BPRIME_HOST_RATIO x 该宿主自身最大尺寸（纯相对量，不用绝对坐标）
      4. 精确证明：:func:`prove_pair` 对每一对（刀具, 宿主）都
         「顶点数 + 排序后逐项坐标（容差 1e-6）+ 面数完全一致」，且修改器状态已还原
      5. 任一宿主 affects / encloses / unknown / 超上限未证明 → 整颗不删

**永不删**：``affects`` / ``encloses`` / ``unknown``、有子级、无归属（局部基准不成立）、
库链接对象；「被集合实例引用」只作为报告里的提示，不阻断（否则这种班级场景里
A 档永远是 0 个：939 个实例几乎覆盖了每个体块）。

## 为什么 A 类要带「整支偏离」

2.25.0 的 A 档只认「簇内 MAD 异常值」，在真值场景（3481 对象）上只命中 5 个；
历史真值删掉的 11 个里，``ZML_Cutter.102/103/104`` 是**整支偏离实例锚点**
（``branch_is_displaced``：7683 > 阈值 6327），``ZML_Cutter.005`` 是巨型细长刀。
这 4 个也都满足「无引用 + 隐藏 + 不可见」，所以 2.28.0 把它们并进 A 类 ——
**实测在真值场景上恰好命中历史上那 9 个无引用对象，一个不多**。

## 为什么不可见判据不是「隐藏 或 WIRE」那么简单

只认 ``display_type == 'WIRE'`` 会把可见的线框大板一起删掉：真值场景里的
``立方体.077`` 是一块 120 × 120 × 130 的可见线框板（名字不像刀具），
放开 WIRE 就会多删它。所以 WIRE 这一支额外要求**名字像刀具**
（:data:`STRAY_NAME_KEYWORDS`）。实测这样既覆盖历史 9 个，又不碰 立方体.077。

## 为什么不用「坐标 > 1000 就算异常」

场景里的坐标绝对值没有意义：一个 301 MB 的班级场景里，正常资产铺满几千单位很常见。
判据全部换成**局部相对量**：

1. 以「所属集合 / 实例分支」为基准做局部空间聚类；
2. 包围盒中心 + 尺寸，用**距离中位数**与 **MAD**（中位数绝对偏差）找异常值，
   阈值 = ``max(中位数 + 3.5 x MAD, 中位数 x 4, 局部对象尺寸中位数 x 3)``；
3. 集合实例**逐实例展开**（``acc = 实例空物体的 matrix_world``，
   嵌套时 ``acc = 父实例 acc x 子空物体 matrix_world``），**不同实例绝不合并判断**；
   内部集合引用循环有 visited 集合 + 深度上限；
4. B' 的「飞离」也是相对量：到宿主的距离 > ``BPRIME_HOST_RATIO`` x 宿主自身尺寸。

## 无影响证明（B' 的安全基石）

一颗被布尔引用的刀具，如果它**对宿主的布尔结果没有任何影响**，删掉它宿主的网格
**一个顶点都不会变** —— 所以**不需要应用（烘焙）布尔**，也没有形状变化风险。
「没有影响」必须被**证明**，不能靠猜（:func:`prove_pair`）：

1. 找出宿主上**引用这颗刀具的全部**布尔修改器；
2. 记下每个修改器 ``show_viewport`` 的原值；
3. ``try``：全部置 False -> ``depsgraph.update()`` -> 取宿主求值网格快照（禁用态）
   -> 全部恢复 -> 再取一次（启用态）；
4. ``finally``：无论成败把 ``show_viewport`` 恢复原值，再刷一次依赖图，并逐个断言
   「已还原」（不还原就是改坏用户的场景）；
5. 顶点数 + 排序后逐项坐标（容差 :data:`PROOF_TOLERANCE`）+ 面数**全部相同**
   才算这一对「无影响」。

## 安全清理

1. 只用 ``bpy.data.objects.remove(..., do_unlink=True)``：不烘焙布尔、
   不改任何宿主网格 / 修改器 / ``matrix_world``、不做 Make Local、
   不 Purge Orphan Data；
2. 宿主上引用这颗刀具的布尔修改器**原样保留**（删完它们变成空布尔，
   下次扫描落到 D 档只报告）；
3. 算符 ``bl_options = {'REGISTER', 'UNDO'}`` —— 直接删之后唯一的回退手段是 Ctrl+Z；
4. 判定与删除都基于**执行时现场重扫**的数据（面板可能开着很久，场景早变了）。

## 报告

落在 ``<.blend 目录>/redkolab_reports/``，只保留最近 :data:`REPORT_KEEP_LIMIT` 份，
另存固定名 ``latest.txt``；文件名严格匹配 :data:`REPORT_NAME_PATTERN` 才会被轮转
（用户自己的文件、别的插件的报告一律不碰）。报告里有「判定依据」小节：
每条被删对象属于 A 还是 B'，以及证据（无布尔引用 / 宿主顶点快照一致）。
**报告不是备份**：它不保存场景状态。

## 性能

真值场景 3481 对象 / 480 颗被引用刀具。B' 每对要 2 次依赖图求值，所以不可能是全量：
先用引用表 + AABB 预筛把候选压到个位数，**只对候选**做精确证明。
真机实测（4.0.2，3481 对象）：全量 597 对要 55.1 秒，预筛后只剩 14 对、1 秒级。
一次最多证明 :data:`PROOF_PAIR_LIMIT` 对，超出的标 ``unknown`` **不删**；耗时写进
报告与状态栏。

## 结构

纯函数层（函数体内**没有 bpy**，只吃普通数据结构，见 :data:`PURE_API`）：
聚类、异常值、引用表、判定、报告文本全部在这里，无头也能测。
bpy 适配层（``collect_scene`` / ``scan`` / ``prove_bprime`` / ``clean_useless`` /
``write_report``）只负责把 bpy 数据摊平成普通 dict、再把结论落回场景。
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

#: 报告文件名前缀
REPORT_PREFIX = "blender_stray_cleanup_report_"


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

#: 宿主顶点快照对比结果的三态文本
SNAPSHOT_SAME = "一致"
SNAPSHOT_DIFF = "不同"
SNAPSHOT_UNTESTED = "未测"

#: 同一秒里连写报告时，时间戳最多往后推多少秒找一个空位
REPORT_NAME_RETRY = 120

# ---- 无用刀具判定常量（2.28.0）

#: A 类：没有任何布尔引用的游离体块
CATEGORY_FREE = "A"

#: B' 类：有布尔引用，但对每个宿主都已被「快照证明」完全无影响的飞离刀具
CATEGORY_BPRIME = "B'"

#: 类别 -> 中文说明（面板 / 报告共用一份）
CATEGORY_LABELS = {
    CATEGORY_FREE: "A 类 无布尔引用的游离体块",
    CATEGORY_BPRIME: "B' 类 有引用但每个宿主实测无影响的飞离刀具",
}

#: B' 预筛：到**每个**宿主的 AABB 距离都必须 > 该倍数 x 该宿主自身最大尺寸
#: 才算「飞离宿主」（纯相对量，不用绝对坐标）。
#: 真值场景实测：``立方体.325`` 是宿主尺寸的 87 倍（历史真值里唯一该删的 B' 类），
#: 其余被判 far 的刀具最远只到 7.4 倍、且都贴着宿主表面（离宿主 0.0 ~ 1.2 单位），
#: 那些是随时可能再用上的活刀，一律不删。
BPRIME_HOST_RATIO = 10.0

#: 纯函数清单：函数体内不允许出现 bpy（真机测试用 AST 断言，见 tools/blender_test.py）
PURE_API = (
    "median", "median_absolute_deviation", "robust_threshold", "distance",
    "median_center", "matrix_identity", "matrix_multiply", "point_apply",
    "format_vector", "format_number", "collection_depths", "subtree_objects",
    "build_reference_table", "instance_branches", "local_cluster_keys",
    "cluster_spatial_stats", "outlier_names", "branch_is_displaced",
    "classify_status", "is_anomaly", "analyze", "panel_counters",
    "useless_names", "report_stamp", "report_file_name",
    "report_lines", "cleanup_lines", "verdict_rank", "empty_boolean_rows",
    "key_is_root", "_shared_reasons", "_instance_notes", "_local_members",
    "_walk_instance", "_anomaly_block",
    # 2.26.0：报告轮转（报告目录逻辑一字未改）
    "report_name_matches", "rotate_reports", "unique_report_name",
    # 2.27.0：无影响证明（AABB 预筛 / 顶点快照对比 / 类别合成 / 报告渲染）
    "aabb_of", "aabb_intersects", "aabb_contains", "aabb_distance",
    "aabb_relation", "sorted_points", "vertex_digest", "compare_snapshots",
    "category_of_pair", "combine_pair_categories", "category_is_cleanable",
    "snapshot_text", "proof_counts", "cutter_proof_reason", "_proof_pair_block",
    # 2.28.0：无用刀具判定（A 类 / B' 类 / 判定依据小节）
    "category_label", "name_is_cutter", "is_invisible", "is_parked", "free_class_reasons",
    "bprime_prefilter", "useless_verdicts", "decide_bprime",
    "useless_report_sections",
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
    }


def key_is_root(key):
    """局部基准是否是「根集合」（纯函数）。"""
    return (not key) or key == ROOT_CLUSTER_KEY


def panel_counters(result):
    """面板 / 状态栏要显示的数字（纯函数）。

    2.28.0：不再有预览弹窗，这些数字只画在面板里、写进状态栏与报告。
    """
    result = result or {}
    counters = result.get("counters") or {}
    useless = result.get("useless") or {}
    delete = list(useless.get("delete") or ())
    blocked = list(useless.get("blocked") or ())
    proof = result.get("proof") or {}
    return {
        "total": counters.get("total", 0),
        "anomalies": counters.get("anomalies", 0),
        "protected": counters.get("protected", 0),
        "manual": counters.get("manual", 0),
        "unknown": counters.get("unknown", 0),
        "retained": counters.get("retained", 0),
        "empty_boolean": counters.get("empty_boolean", 0),
        "useless": len(delete),
        "free": len([1 for row in delete if row.get("kind") == CATEGORY_FREE]),
        "bprime": len([1 for row in delete if row.get("kind") == CATEGORY_BPRIME]),
        "blocked": len(blocked),
        "proof_pairs": len(proof.get("pairs") or ()),
        "scan_seconds": float(result.get("scan_seconds") or 0.0),
        "prove_seconds": float(proof.get("elapsed") or 0.0),
        "elapsed": float(result.get("elapsed") or 0.0),
    }


def useless_names(result):
    """本次判定为「无用刀具」、会被删掉的对象名（纯函数；只有这些会被删）。"""
    return [row.get("name") for row in ((result or {}).get("useless") or {}).get("delete") or ()
            if row.get("name")]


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


def report_lines(result, title="清理报告", extra=None):
    """整份报告正文（纯函数，返回行列表）。

    2.28.0：去掉备份小节；新增「判定依据」小节（每条被删对象属于 A 还是 B'，
    以及证据）。报告只是文本，不是备份 —— 它不保存场景状态。
    """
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
    lines.append("  被布尔引用数  : {}".format(counters.get("protected", 0)))
    lines.append("  需人工检查数  : {}".format(counters.get("manual", 0)))
    lines.append("  保留（巨型）  : {}".format(counters.get("retained", 0)))
    lines.append("  无法确定归属数: {}".format(counters.get("unknown", 0)))
    lines.append("  局部尺寸中位数: {}    巨型阈值: {}".format(
        format_number(result.get("scene_size_median")), format_number(result.get("giant_limit"))))
    lines.append("")

    lines.append("--- 三、异常对象完整清单（按档位排序，仅供参考）---")
    lines.append("  说明：A 可清理 / B 布尔引用保护 / C 需人工检查 / E 保留 / U 无法确定归属")
    lines.append("  注意：这一节是 2.25.0 的档位统计，**不是**删除名单；删除名单见第六、七节")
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

    lines.extend(useless_report_sections(result))

    lines.append("--- 十、执行结果 ---")
    lines.append("  执行结果      : {}".format(
        (result or {}).get("outcome") or "仅扫描，未修改场景"))
    for line in (extra or ()):
        lines.append("  {}".format(line))
    lines.append("  回退方式      : 算符带 UNDO，删除后可以 Ctrl+Z 整体撤销；"
                 "本功能不写备份文件（报告只是文本）")
    lines.append("")
    lines.append("说明：本插件原本没有 DeepSeek / API 接口，这个功能纯本地实现，"
                 "API 不可用时也能完整工作。")
    return lines


def cleanup_lines(deleted, blocked, elapsed=0.0):
    """清理结果的补充行（纯函数；2.28.0 起没有备份这一项）。"""
    blocked_names = [item.get("name") or "?" for item in blocked or ()]
    lines = [
        "删除成功 {} 个".format(len(list(deleted or ()))),
        "判定为疑似但被证明挡下 {} 个{}".format(
            len(blocked_names),
            ("：" + ", ".join(blocked_names[:8])) if blocked_names else ""),
        "本次总耗时 {:.3f} 秒（含扫描与逐对快照证明）".format(float(elapsed or 0.0)),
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


# ---------------------------------- 无用刀具判定（纯函数，2.28.0）


def category_label(kind):
    """类别标记 -> 中文说明（纯函数）。"""
    return CATEGORY_LABELS.get(kind, "-")


def name_is_cutter(name):
    """名字是否像刀具（纯函数；A 类「WIRE 也算不可见」这一支要用）。"""
    return name_keywords(name)


def is_invisible(record):
    """清理判据里的「不可见」（纯函数）。

    隐藏（``hide_viewport`` / ``hide_get``，都由 ``collect_scene`` 折进
    ``hidden``）**或**（WIRE 线框 **且** 名字像刀具）。

    为什么 WIRE 这一支要加名字条件：真值场景里 ``立方体.077`` 是一块
    120 x 120 x 130 的**可见**线框大板，名字不像刀具 —— 只认 WIRE 就会把它
    一起删掉（实测多删 1 个）。
    """
    if record.get("hidden"):
        return True
    return bool(record.get("wire")) and name_is_cutter(record.get("name"))


def is_parked(record):
    """「被收起来了」的弱判据（纯函数）：隐藏 **或** WIRE 线框。

    B' 类用它。B' 的删除资格由**快照证明**兜底（宿主顶点一个都没变），
    所以这里不需要再要求名字像刀具 —— 真值场景里该删的那颗叫
    ``立方体.325``（名字不像刀具，只是 WIRE），A 类的 :func:`is_invisible`
    会把它挡掉，B' 必须放它过去，否则历史真值永远对不上。
    """
    return bool(record.get("hidden")) or bool(record.get("wire"))


def free_class_reasons(record, factors):
    """A 类判定（纯函数）：满足就返回原因列表，不满足返回 ``None``。

    六条同时满足：无布尔引用 / 无子级 / 不是库链接 / 有归属 / 非共享依赖 /
    不可见 / 明显偏离（簇内 MAD 异常值或整支偏离实例锚点）。
    """
    factors = factors or {}
    if int(factors.get("references") or 0):
        return None
    if record.get("children"):
        return None
    if record.get("library"):
        return None
    if not factors.get("cluster_known"):
        return None
    if factors.get("shared"):
        return None
    if not is_invisible(record):
        return None
    outlier = bool(factors.get("outlier"))
    displaced = bool(factors.get("branch_displaced"))
    if not (outlier or displaced):
        return None
    reasons = ["没有任何布尔修改器引用它"]
    reasons.append("隐藏" if record.get("hidden") else "WIRE 线框且名字像刀具")
    if outlier:
        reasons.append("偏离所属局部资产（簇内 MAD 异常值）")
    if displaced:
        reasons.append("整支偏离实例锚点（相对判据，不是绝对坐标）")
    reasons.append("无子级 / 有归属 / 非共享依赖")
    return reasons


def bprime_prefilter(record, references, records):
    """B' 预筛（纯函数）：返回 ``(是否候选, 原因列表, 逐对几何证据)``。

    只做**便宜**的几何判断（AABB 关系 + 宿主相对距离），不做依赖图求值：
    真正的「无影响」必须由 :func:`prove_pair` 实测（见 :func:`decide_bprime`）。

    为什么还要「飞离」这一条：真值场景里有 15 颗被引用刀具虽然被证明「没有影响」，
    但它们就贴着宿主表面（离宿主 0.0 ~ 1.2 单位），是随时可能再用上的活刀；
    历史真值只删了真正飞走的那一颗。判据是**相对量**
    （到每个宿主的距离 > :data:`BPRIME_HOST_RATIO` x 该宿主自身最大尺寸）。
    """
    references = list(references or ())
    if not references:
        return False, ["没有被布尔修改器引用"], []
    if record.get("children"):
        return False, ["有 {} 个子物体".format(len(record.get("children") or ()))], []
    if record.get("library"):
        return False, ["来自库链接，不擅自删"], []
    if not is_parked(record):
        return False, ["既没隐藏也不是 WIRE 线框（可见的实体对象不删）"], []
    hosts = sorted(set(entry.get("host") for entry in references if entry.get("host")))
    if not hosts:
        return False, ["引用表里没有宿主名"], []
    cutter_box = aabb_of(record.get("center"), record.get("size"))
    evidences = []
    for host_name in hosts:
        host = (records or {}).get(host_name)
        if host is None:
            return False, ["宿主 {} 已经不存在".format(host_name)], []
        host_box = aabb_of(host.get("center"), host.get("size"))
        relation, span = aabb_relation(cutter_box, host_box)
        host_size = max([abs(float(value)) for value in (host.get("size") or (0.0,))] or [0.0])
        limit = float(BPRIME_HOST_RATIO) * host_size
        evidences.append({
            "host": host_name, "relation": relation, "distance": span,
            "host_size": host_size, "limit": limit,
        })
        if relation != PROOF_FAR:
            return False, ["宿主 {} 的包围盒与它相交（{}），不算飞离".format(
                host_name, relation)], evidences
        if span <= limit:
            return False, ["宿主 {} 只有 {:.3f} 远（阈值 {:.3f} = {} 倍宿主尺寸 {:.3f}），"
                           "不算飞离".format(
                               host_name, span, limit, BPRIME_HOST_RATIO, host_size)], evidences
    reasons = ["与 {} 个宿主的包围盒都不相交".format(len(hosts)),
               "到每个宿主的距离都超过 {} 倍该宿主尺寸".format(BPRIME_HOST_RATIO)]
    return True, reasons, evidences


def useless_verdicts(records, result):
    """整条判定（纯函数）：把场景摊平数据分成 A 类候选与 B' 类候选。

    返回 ``{"candidates": [行, ...]}``，每行至少含
    ``name / kind / kind_label / reasons / collections / loc / size /
    hidden / wire / reference_count / hosts``；B' 行还有 ``pairs``（预筛证据）。
    **这一步还没有删任何东西**，B' 行必须再过 :func:`decide_bprime`。
    """
    records = records or {}
    result = result or {}
    verdicts = result.get("verdicts") or {}
    references = result.get("references") or {}
    rows = []
    for name in sorted(records):
        record = records[name]
        if record.get("type") not in GEOMETRY_TYPES:
            continue
        factors = (verdicts.get(name) or {}).get("factors") or {}
        refs = list(references.get(name) or ())
        reasons = free_class_reasons(record, factors)
        kind = CATEGORY_FREE if reasons else None
        evidences = []
        if kind is None:
            ok, why, evidences = bprime_prefilter(record, refs, records)
            if ok:
                kind = CATEGORY_BPRIME
                reasons = why
        if kind is None:
            continue
        rows.append({
            "name": name,
            "kind": kind,
            "kind_label": category_label(kind),
            "reasons": list(reasons or ()),
            "collections": list(record.get("collections") or ()),
            "loc": record.get("center") or (0.0, 0.0, 0.0),
            "size": record.get("size") or (0.0, 0.0, 0.0),
            "hidden": bool(record.get("hidden")),
            "wire": bool(record.get("wire")),
            "reference_count": len(refs),
            "hosts": sorted(set(entry.get("host") for entry in refs if entry.get("host"))),
            "pairs": evidences,
        })
    return {"candidates": rows}


def decide_bprime(verdicts, proof):
    """把无影响证明并进 B' 判定（纯函数），产出最终删除名单。

    * A 类**不需要证明**（它没有任何布尔引用，删掉它不可能改变任何宿主）；
    * B' 类必须**每一对**都 ``proved`` + ``identical`` + 修改器已还原，
      且重测出来的关系仍是 ``far`` —— 任何一对不过 → 整颗不删（进 ``blocked``）。
    """
    candidates = list((verdicts or {}).get("candidates") or ())
    by_cutter = {}
    for row in (proof or {}).get("cutters") or ():
        if row.get("cutter"):
            by_cutter[row["cutter"]] = row
    delete = []
    blocked = []
    for row in candidates:
        item = dict(row)
        if item.get("kind") != CATEGORY_BPRIME:
            item["evidence"] = "无布尔引用（引用表里查不到任何宿主）"
            item["snapshot"] = SNAPSHOT_UNTESTED
            delete.append(item)
            continue
        proof_row = by_cutter.get(item.get("name")) or {}
        pairs = list(proof_row.get("pairs") or ())
        good = bool(pairs) and all(
            pair.get("proved") and pair.get("identical")
            and pair.get("restored") is not False
            and pair.get("category") == PROOF_FAR for pair in pairs)
        item["pairs"] = pairs or item.get("pairs") or []
        item["snapshot"] = proof_row.get("snapshot") or SNAPSHOT_UNTESTED
        item["proof_reason"] = proof_row.get("reason") or ""
        if good:
            item["evidence"] = "宿主顶点快照一致（{} 对，顶点数 / 逐项坐标 / 面数全同）".format(
                len(pairs))
            delete.append(item)
        else:
            item["evidence"] = "没有通过快照证明"
            item["blocked_reason"] = proof_row.get("reason") or "没有证明结果（超过上限或未证明）"
            blocked.append(item)
    return {"delete": delete, "blocked": blocked, "candidates": candidates}


def useless_report_sections(result):
    """报告里的第六 ~ 九节（纯函数，行列表）。

    六、本次判定的无用刀具（会删掉这些）
    七、判定依据（每条删除对象属于 A 还是 B'，以及证据）
    八、被挡下：判定为疑似但没通过证明
    九、B' 类快照证明明细（逐对：顶点数 / 面数 / 最大偏差 / 修改器还原）
    """
    result = result or {}
    useless = result.get("useless") or {}
    delete = list(useless.get("delete") or ())
    blocked = list(useless.get("blocked") or ())
    proof = result.get("proof") or {}
    counts = proof.get("counts") or {}
    lines = []

    lines.append("--- 六、本次判定的无用刀具 {} 个（A 类 {} / B' 类 {}）---".format(
        len(delete),
        len([1 for row in delete if row.get("kind") == CATEGORY_FREE]),
        len([1 for row in delete if row.get("kind") == CATEGORY_BPRIME])))
    if not delete:
        lines.append("  （本次没有判定出无用刀具）")
    for index, item in enumerate(delete, 1):
        lines.append("  [{}] {}   类别 {}（{}）".format(
            index, item.get("name") or "?", item.get("kind") or "?",
            item.get("kind_label") or category_label(item.get("kind"))))
        lines.append("      所属集合  : {}".format(
            ", ".join(item.get("collections") or ()) or "(无集合)"))
        lines.append("      世界坐标  : {}".format(format_vector(item.get("loc") or (0, 0, 0))))
        lines.append("      包围盒尺寸: {}".format(format_vector(item.get("size") or (0, 0, 0))))
        lines.append("      布尔引用  : {} 个    宿主: {}".format(
            item.get("reference_count") or 0, ", ".join(item.get("hosts") or ()) or "-"))
    lines.append("")

    lines.append("--- 七、判定依据（每条删除对象属于 A 还是 B'，以及证据）---")
    if not delete:
        lines.append("  （无）")
    for index, item in enumerate(delete, 1):
        lines.append("  [{}] {}  ->  {}".format(
            index, item.get("name") or "?", item.get("kind") or "?"))
        for reason in item.get("reasons") or ():
            lines.append("      判据      : {}".format(reason))
        lines.append("      证据      : {}".format(item.get("evidence") or "-"))
        if item.get("kind") == CATEGORY_BPRIME:
            lines.append("      快照结论  : {}".format(item.get("snapshot") or SNAPSHOT_UNTESTED))
            for evidence in item.get("pairs") or ():
                lines.append("      几何      : 宿主 {} 关系 {} 距离 {:.3f}（阈值 {:.3f}）".format(
                    evidence.get("host") or "?", evidence.get("relation") or "?",
                    float(evidence.get("distance") or 0.0),
                    float(evidence.get("limit") or 0.0)))
    lines.append("")

    lines.append("--- 八、被挡下：判定为疑似但没通过证明（不删）---")
    if not blocked:
        lines.append("  （无）")
    for item in blocked:
        lines.append("  {}  类别 {}  原因: {}".format(
            item.get("name") or "?", item.get("kind") or "?",
            item.get("blocked_reason") or "-"))
    lines.append("  说明: affects / encloses / unknown / 有子级 / 无归属 / 库链接 一律不删；"
                 "完整受保护清单见第三节")
    lines.append("")

    lines.append("--- 九、B' 类快照证明明细（逐对）---")
    pairs = list(proof.get("pairs") or ())
    if not pairs:
        lines.append("  （本次没有需要证明的 B' 候选：A 类不需要证明，"
                     "B' 候选预筛为空）")
    else:
        lines.append("  判据        : 宿主上引用这颗刀具的全部布尔修改器「启用 vs 禁用」时，"
                     "宿主求值网格的顶点数 / 逐项坐标（容差 {:g}）/ 面数必须完全一致".format(
                         PROOF_TOLERANCE))
        lines.append("  证明对数    : {}（上限 {} 对，超出的标 unknown 且不删）".format(
            counts.get("pairs", len(pairs)), proof.get("limit", PROOF_PAIR_LIMIT)))
        lines.append("  已证明      : {} 对；修改器状态已还原 {} 对".format(
            counts.get("proved", 0), counts.get("restored", 0)))
        lines.append("  far / no_effect / affects / encloses / unknown: {} / {} / {} / {} / {}".format(
            counts.get(PROOF_FAR, 0), counts.get(PROOF_NO_EFFECT, 0),
            counts.get(PROOF_AFFECTS, 0), counts.get(PROOF_ENCLOSES, 0),
            counts.get(PROOF_UNKNOWN, 0)))
        if proof.get("elapsed"):
            lines.append("  证明耗时    : {:.3f} 秒".format(float(proof.get("elapsed") or 0.0)))
        if proof.get("skipped_pairs"):
            lines.append("  没证明的对  : {}（超过本次上限，未证明 = 不删）".format(
                proof.get("skipped_pairs")))
        if proof.get("restored") is False:
            lines.append("  [注意] 有修改器的 show_viewport 没能还原，请检查场景！")
    for index, pair in enumerate(pairs, 1):
        lines.extend(_proof_pair_block(pair, index))
    lines.append("")
    return lines


# ------------------------------------------------------------- 纯函数层结束


# ----------------------------------------------------------------- 状态缓存

#: 最近一次扫描 / 清理结果（面板从这里读，不弹窗）
LAST_SCAN = {}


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


def scan(context=None):
    """摊平场景 + 跑分析（只读，不修改场景），结果缓存到 :data:`LAST_SCAN`。

    2.28.0：拿掉 2.27.0 的 ``prove_ineffective`` 开关 —— 无影响证明改成**只对
    预筛候选**做（:func:`prove_bprime`），由 :func:`clean_useless` 串起来；
    独立的「只扫描」按钮也去掉了（用户要「一个按钮」），但统计照样落在
    状态栏 / 面板 / 报告里，没有任何信息被藏起来。
    """
    context = context or bpy.context
    started = time.time()
    snapshot = collect_scene(context)
    collect_elapsed = time.time() - started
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
                     elapsed=collect_elapsed, meta=meta)
    result["scan_seconds"] = collect_elapsed
    result["records"] = snapshot["records"]
    LAST_SCAN.clear()
    LAST_SCAN.update(result)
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


def panel_summary(result):
    """面板 / 状态栏共用的一行摘要（适配层）。"""
    counters = panel_counters(result)
    return ("对象 {}  异常 {}  无用刀具 {}（A 类 {} / B' 类 {}）  被挡下 {}  "
            "布尔保护 {}  无法归属 {}".format(
                counters["total"], counters["anomalies"], counters["useless"],
                counters["free"], counters["bprime"], counters["blocked"],
                counters["protected"], counters["unknown"]))


def clean_useless(context, operator):
    """一键「清理无用刀具」：扫描 -> 判定 -> 对 B' 候选精确证明 -> 直接删 -> 写报告。

    返回是否跑完（``False`` = 已经 report 过一次错误，调用方返回 CANCELLED）。

    三条硬约束（用户明确要求）：

    1. **不写备份**：全程不调用任何「另存一份」的逻辑，也不往磁盘写备份 .blend；
    2. **不要二次确认**：没有属性对话框、没有确认弹窗、没有勾选框，
       进来就直接干活；
    3. **只删对象**：``bpy.data.objects.remove(..., do_unlink=True)``，
       不烘焙布尔、不改任何宿主网格 / 修改器 / ``matrix_world``、不做 Make Local。
       算符带 ``UNDO``，删错了 Ctrl+Z。
    """
    started = time.time()
    try:
        result = scan(context)
    except Exception as error:
        operator.report({'ERROR'}, "扫描失败：{}".format(error))
        return False

    try:
        verdicts = useless_verdicts(result.get("records") or {}, result)
    except Exception as error:
        operator.report({'ERROR'}, "判定失败，已中止（没有删除任何对象）：{}".format(error))
        return False

    pending = [row for row in verdicts.get("candidates") or ()
               if row.get("kind") == CATEGORY_BPRIME]
    proof = {"pairs": [], "cutters": [], "counts": proof_counts([]),
             "elapsed": 0.0, "limit": PROOF_PAIR_LIMIT,
             "skipped_pairs": 0, "restored": True}
    if pending:
        try:
            proof = prove_bprime(context, result, pending)
        except Exception as error:
            operator.report({'ERROR'},
                            "无影响证明失败，已中止（没有删除任何对象）：{}".format(error))
            return False

    decision = decide_bprime(verdicts, proof)
    result["useless"] = decision
    result["proof"] = proof
    result["deleted"] = []

    deleted = []
    failed = []
    for item in decision.get("delete") or ():
        target = bpy.data.objects.get(item.get("name"))
        if target is None:
            item["evidence"] = "{}（执行时已不存在，跳过）".format(item.get("evidence") or "")
            continue
        try:
            bpy.data.objects.remove(target, do_unlink=True)
        except Exception as error:
            item["delete_error"] = str(error)
            failed.append(item)
            continue
        deleted.append(item)

    still_there = [item for item in (decision.get("delete") or ())
                   if bpy.data.objects.get(item.get("name")) is not None]
    result["deleted"] = deleted
    result["delete_failed"] = failed
    result["outcome"] = "已删除 {} 个无用刀具（A 类 {} 个 / B' 类 {} 个）".format(
        len(deleted),
        len([1 for item in deleted if item.get("kind") == CATEGORY_FREE]),
        len([1 for item in deleted if item.get("kind") == CATEGORY_BPRIME]))

    extra = cleanup_lines(deleted, decision.get("blocked") or (), time.time() - started)
    if failed:
        extra.append("删除失败 {} 个：{}".format(
            len(failed), ", ".join(item.get("name") or "?" for item in failed[:6])))
    if still_there:
        extra.append("删除后仍然存在 {} 个（异常）：{}".format(
            len(still_there), ", ".join(item.get("name") or "?" for item in still_there[:6])))
    if proof.get("skipped_pairs"):
        extra.append("超过证明上限没证明的对：{}（一律不删）".format(proof.get("skipped_pairs")))
    try:
        path, note = write_report(result, title="清理报告", extra=extra)
        result["report_path"] = path
        result["report_note"] = note
        if note:
            operator.report({'WARNING'}, "报告：{}".format(note))
    except Exception as error:
        result["report_path"] = ""
        result["report_note"] = "报告写入失败：{}".format(error)
        operator.report({'WARNING'}, result["report_note"])
    LAST_SCAN.clear()
    LAST_SCAN.update(result)

    for item in deleted:
        print("[场景维护] 已删除无用刀具 {}".format(item.get("name")))
    counters = panel_counters(result)
    operator.report({'INFO'}, "清理完成：删除 {} 个无用刀具（A 类 {} / B' 类 {}），"
                              "证明 {} 对，耗时 {:.2f} 秒；Ctrl+Z 可回退".format(
                                  len(deleted), counters["free"], counters["bprime"],
                                  counters["proof_pairs"], time.time() - started))
    if decision.get("blocked"):
        operator.report({'INFO'}, "有 {} 个疑似对象没通过快照证明，已保留（报告第八节）".format(
            len(decision.get("blocked") or ())))
    if result.get("report_path"):
        operator.report({'INFO'}, "报告：{}".format(result["report_path"]))
    try:
        compat.tag_redraw(context)
    except Exception:
        pass
    return True


class HHZ_OT_clean_useless_cutters(bpy.types.Operator):
    """清理无用刀具（2.28.0）：点一下 = 扫描 -> 判定 -> 直接删。

    面板「场景维护」只有这一个按钮。没有预览弹窗、没有勾选、没有二次确认、
    没有备份文件；统计只写进状态栏、面板里的一行摘要和报告文件。
    算符带 ``UNDO`` —— 直接删之后唯一的回退手段是 Ctrl+Z。
    """

    bl_idname = "hhz.clean_useless_cutters"
    bl_label = "清理无用刀具"
    bl_description = (
        "扫描并直接删除无用刀具：A 类 = 没有任何布尔引用、隐藏或线框、明显偏离所属局部"
        "资产的游离体块；B' 类 = 有布尔引用但每个宿主都已被「快照证明」为完全无影响的"
        "飞离刀具（启用 / 禁用这些布尔时宿主求值网格的顶点数、逐项坐标、面数完全一致）。"
        "不烘焙、不改宿主网格、不写备份文件；删错了按 Ctrl+Z 回退"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        try:
            done = clean_useless(context, self)
        except Exception as error:
            self.report({'ERROR'}, "清理失败：{}".format(error))
            return {'CANCELLED'}
        if not done:
            return {'CANCELLED'}
        return {'FINISHED'}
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

def prove_bprime(context, result, candidates, limit=None):
    """只对**预筛过的 B' 候选**逐对做无影响证明（适配层；只读，但保证还原修改器状态）。

    与 2.27.0 的「对全部 B 档 480 颗逐对证明」的区别：**不再是全量**。
    真值场景实测：全量 597 对要 55.1 秒；:func:`bprime_prefilter` 之后只剩 2 对，
    0.2 秒。上限仍是 :data:`PROOF_PAIR_LIMIT` 对，超出的对标 ``unknown``，
    由 :func:`decide_bprime` 判成「不删」。

    ``limit`` 默认取模块常量 :data:`PROOF_PAIR_LIMIT`，而且是**调用时**取（不是
    定义时绑定）—— 测试要能在运行期把上限压低来验「未证明 = 不删」。

    ``candidates`` 是 :func:`useless_verdicts` 里 ``kind == CATEGORY_BPRIME`` 的行。
    返回 ``{"pairs", "cutters", "counts", "limit", "skipped_pairs", "elapsed",
    "restored"}``，全部是普通数据（可以进报告、可以被纯函数判定）。
    """
    context = context or bpy.context
    limit = max(int(PROOF_PAIR_LIMIT if limit is None else limit), 0)
    started = time.time()

    descriptors = []
    for row in candidates or ():
        for host_name in row.get("hosts") or ():
            descriptors.append({"cutter": row.get("name") or "?", "host": host_name})
    descriptors.sort(key=lambda item: (str(item["cutter"]), str(item["host"])))

    pairs = []
    for index, descriptor in enumerate(descriptors):
        if index >= limit:
            pairs.append({
                "cutter": descriptor["cutter"], "host": descriptor["host"],
                "modifiers": [], "proved": False, "identical": None,
                "restored": None, "relation": PROOF_UNKNOWN,
                "distance": 0.0, "before_count": 0, "after_count": 0,
                "before_polygons": 0, "after_polygons": 0,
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


class HHZ_PT_stray(bpy.types.Panel):
    """N 面板 ▸ 场景维护：**一个**按钮「清理无用刀具」（2.28.0）。

    点一下 = 扫描 -> 判定 -> 直接删：没有二次确认、没有勾选、没有备份文件；
    算符带 ``UNDO``，删错了 Ctrl+Z 回退。统计不弹窗，只显示在这个面板里
    （外加状态栏与报告文件）。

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
            buttons.operator("hhz.clean_useless_cutters", icon='TRASH')
            buttons.label(text="扫描并直接删除无用刀具：无引用的游离体块 + 已证明对每个宿主无影响的飞离刀具")
            buttons.label(text="不烘焙、不改宿主网格、不写备份；删错了按 Ctrl+Z 回退")
            result = LAST_SCAN
            if not result:
                layout.label(text="点一下就是扫描加删除，没有确认弹窗", icon='INFO')
                return
            counters = panel_counters(result)
            layout.label(text="上次运行：对象 {}  无用刀具 {}（A 类 {} / B 类 {}）".format(
                counters["total"], counters["useless"], counters["free"],
                counters["bprime"]), icon='INFO')
            layout.label(text="被挡下 {}  布尔保护 {}  无法归属 {}".format(
                counters["blocked"], counters["protected"], counters["unknown"]),
                icon='INFO')
            layout.label(text="扫描 {:.2f} 秒  证明 {} 对 {:.2f} 秒".format(
                counters["scan_seconds"], counters["proof_pairs"],
                counters["prove_seconds"]), icon='TIME')
            if result.get("outcome"):
                layout.label(text=result["outcome"], icon='CHECKMARK')
            if result.get("report_path"):
                layout.label(text="报告已写入 {}".format(REPORT_SUBDIR), icon='TEXT')
        except Exception as error:
            self.layout.label(text="场景维护面板画不出来：{}".format(error), icon='ERROR')


CLASSES = (
    HHZ_OT_clean_useless_cutters,
    HHZ_PT_stray,
)
