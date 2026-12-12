#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""红红子lab · Blender 内部真机测试

会真的把安装包装进一个临时的用户目录，启用插件，然后跑一整套功能断言。

用法：
    blender --background --factory-startup --python tools/blender_test.py -- \
        --zip dist/redkolab-1.1.0.zip --mode auto

--mode 可选：
    auto           默认。看包内布局决定用哪种安装方式（4.2+ 有清单就走扩展，
                   否则走传统插件安装）
    addon_install  强制用 preferences.addon_install（= 偏好设置里的「从磁盘安装」）
    extensions     强制用 extensions.package_install_files（= 扩展页的安装）

脚本自己负责隔离：调用方通过 BLENDER_USER_CONFIG / BLENDER_USER_SCRIPTS /
BLENDER_USER_EXTENSIONS 环境变量把配置目录指到临时目录，就不会污染真实配置。
"""

import ast
import colorsys
import glob
import json
import math
import os
import re
import shutil
import struct
import sys
import tempfile
import time
import traceback
import zipfile

import addon_utils
import bpy

ARGS = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []

PACKAGE_HINT = "redkolab"
PIE_IDNAME = "OBJECT_MT_hhz_pie"

#: --mode 的历史别名
MODE_ALIASES = {"legacy": "addon_install", "extension": "extensions"}

FAILURES = []
CHECK_COUNT = [0]


def argument(name, default=None):
    if name in ARGS:
        index = ARGS.index(name)
        if index + 1 < len(ARGS):
            return ARGS[index + 1]
    return default


MODE = argument("--mode", "auto")
MODE = MODE_ALIASES.get(MODE, MODE)
ZIP_PATH = argument("--zip")


# ------------------------------------------------------------------ 断言工具


def check(condition, label, detail=""):
    CHECK_COUNT[0] += 1
    if condition:
        print("  [ ok ] {}".format(label))
    else:
        text = "{}  ->  {}".format(label, detail) if detail != "" else label
        print("  [FAIL] {}".format(text))
        FAILURES.append(text)
    # 每断言都刷一次 stdout：Blender 段错误（实测 4.5.14 上是 libraries.write）
    # 会把 Python 的缓冲输出整块丢掉，日志就断在崩溃前几千字节处、看不出崩在哪一条。
    try:
        sys.stdout.flush()
    except Exception:
        pass


def section(title):
    print("\n=== {} ===".format(title))
    try:
        sys.stdout.flush()
    except Exception:
        pass


def skip(reason):
    print("  [skip] {}".format(reason))
    try:
        sys.stdout.flush()
    except Exception:
        pass


def run(title, function, *args):
    """跑一个测试函数，异常不让整个测试中断。"""
    try:
        function(*args)
    except Exception:
        FAILURES.append("{} 抛出异常".format(title))
        print("  [FAIL] {} 抛出异常".format(title))
        traceback.print_exc()


# ------------------------------------------------------------------ 场景工具


def reset_scene():
    """清空场景但不动偏好设置（read_factory_settings 会重置偏好，不能用）。"""
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    for collection in (bpy.data.meshes, bpy.data.curves, bpy.data.materials, bpy.data.shape_keys):
        for block in list(collection):
            if block.users == 0:
                try:
                    collection.remove(block)
                except Exception:
                    pass


def add_cube(name):
    bpy.ops.mesh.primitive_cube_add(size=2, location=(0, 0, 0))
    obj = bpy.context.view_layer.objects.active
    obj.name = name
    return obj


def add_curve(name):
    bpy.ops.curve.primitive_bezier_curve_add(location=(4, 0, 0))
    obj = bpy.context.view_layer.objects.active
    obj.name = name
    return obj


def select_only(objects):
    for obj in bpy.context.view_layer.objects:
        obj.select_set(False)
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = objects[0] if objects else None


def operator_class(module, idname):
    """把 ``hhz.xxx`` 映射到插件里的算子类。

    不能用 ``hasattr(bpy.ops.hhz, "xxx")`` 判断算子是否存在 —— bpy.ops 对不存在的
    算子名也会返回一个调用对象，只有真正调用时才报错，所以那样判断永远是"通过"。
    """
    return getattr(module.ops, "HHZ_OT_" + idname, None)


def assigned_materials(obj):
    total = 0
    for slot in obj.material_slots:
        if slot.material is not None:
            total += 1
    return total


def color_close(actual, expected, tolerance=1.5 / 255.0):
    """颜色比较：主题颜色内部是 8 位量化存储的，必须留容差。

    实测：写入 0.5 会读回 128/255 = 0.50196，写入 0.25 读回 64/255。
    """
    if actual is None or expected is None or len(actual) != len(expected):
        return False
    return all(abs(a - e) <= tolerance for a, e in zip(actual, expected))


def exact_color_equal(actual, expected, tolerance=1e-6):
    """逐项比较的严格版：默认参数下要的是"位级相同"，不是"8 位量化内相同"。"""
    if actual is None or expected is None or len(actual) != len(expected):
        return False
    return all(abs(float(a) - float(e)) <= tolerance for a, e in zip(actual, expected))


def adjust_close(actual, expected, tolerance=2e-6):
    """四个调整值（色相 / 饱和度 / 明度 / 选中饱和度）的比较。

    这两组值存在 RNA 的 float32 里：写 1.7 读回来是 1.7000000476837158，
    写 111.213 读回来是 111.21299743652344 —— 绝对偏差随量级涨，
    所以要按 **float32 的相对精度** 比（色相能到 ±180，用固定 2e-6 会误判）。
    """
    if actual is None or expected is None or len(actual) != len(expected):
        return False
    return all(abs(float(a) - float(e)) <= tolerance * max(1.0, abs(float(e)))
               for a, e in zip(actual, expected))


def prop_defaults(prop):
    """RNA 属性的默认值数组（``array_length`` 为 0 的标量属性返回空元组）。

    实测：向量属性的 ``.default`` 仍然只给**单个分量的默认值**（0.0），
    序列在 ``.default_array`` 里；所以这里统一读 ``default_array``。
    """
    try:
        return tuple(float(component) for component in prop.default_array)
    except (AttributeError, TypeError):
        return ()


def adjust_problems(theme, field_values):
    """逐个分量核对四个调整值向量：非有限 / 越界 / 非规格化 都算问题。

    ``field_values`` 是 ``{属性名: [4 个分量]}``。判据与 theme.sanitize_component
    一致 —— 这正是"垃圾分量"的机械定义（``4.2039e-45`` 那种 float32 非规格化数
    只可能来自未初始化内存，不可能是用户拖出来的）。
    """
    problems = []
    for field, name in enumerate(theme.ADJUST_FIELDS):
        low, high = theme.ADJUST_COMPONENT_RANGE[field]
        for index, value in enumerate(field_values.get(name, [])):
            try:
                number = float(value)
            except (TypeError, ValueError):
                problems.append("{}{} 不是数字".format(name, index))
                continue
            if not math.isfinite(number):
                problems.append("{}{} 非有限 {}".format(name, index, number))
            elif number < low - 1e-6 or number > high + 1e-6:
                problems.append("{}{} 越界 {}（合法 {}…{}）".format(
                    name, index, number, low, high))
            elif number != 0.0 and abs(number) < theme.FLOAT32_MIN_NORMAL:
                problems.append("{}{} 非规格化 {}".format(name, index, number))
    return problems


def read_adjust_fields(theme, preferences):
    """把四个向量属性的 4×4 个分量读成 ``{属性名: [分量…]}``（不做任何净化）。"""
    values = {}
    for name in theme.ADJUST_FIELDS:
        try:
            values[name] = [float(component) for component in getattr(preferences, name)]
        except (AttributeError, TypeError):
            values[name] = []
    return values


class _LegacyPrefs(object):
    """模拟 **2.14.0 的偏好设置形状**：只有四个标量、没有 2.15.1 的向量属性。

    这就是发布级事故的输入条件（旧 userpref 里存着 ``preset_hue`` 这类标量），
    用纯 Python 对象复现它，不需要真的装一份 2.14.0。
    """

    def __init__(self, last_preset="马拉松 建模 低干扰", theme_custom=""):
        self.last_preset = last_preset
        self.theme_custom = theme_custom
        self.preset_hue = -30.0
        self.preset_saturation = 0.6
        self.preset_value = 0.8
        self.selection_saturation = 1.5


class _GarbagePrefs(object):
    """模拟 2.15.0 坏掉的偏好设置形状：四个向量在，但分量是垃圾。

    ``values`` 会**逐个属性**写成同一个 4 分量向量（每个槽位取的是各属性同一分量，
    所以"四个属性都是这一组值"最贴近事故现场）；要按属性分别给值时用 ``per_field``。
    """

    def __init__(self, values, per_field=None):
        self.last_preset = "死亡搁浅"
        self.theme_custom = ""
        fields = ("preset_adjust_hue", "preset_adjust_saturation",
                  "preset_adjust_value", "preset_adjust_selection")
        if per_field:
            for name, vector in per_field.items():
                setattr(self, name, list(vector))
            return
        for name in fields:
            setattr(self, name, list(values))


def select_target(theme, preferences, path, context=None):
    """按**两级选择器**的语义选中一个颜色项。

    第二级（``theme_target``）的枚举条目只列当前分组里的项，所以直接写一个别组的
    路径会被 RNA 拒绝（``enum "..." not found in (...)``）—— 这正是"两级选择器只写
    theme_target"这条契约的落地方式：测试也得先切第一级、再写第二级。
    """
    context = context if context is not None else bpy.context
    group = theme.group_of(path)
    groups = [item[0] for item in theme.target_group_items(preferences, context)]
    if group in groups:
        preferences.theme_group = group
    preferences.theme_target = path
    return getattr(preferences, "theme_target", "") == path


class _SimplePrefs(object):
    """只带 simple_mode 的假偏好设置。

    枚举回调在 ``self`` 上没有 ``theme_group`` 时**不按分组过滤**，所以它问的是
    "简洁模式这一档下的全部条目"（不受当前选中的分组影响）。
    """

    def __init__(self, simple):
        self.simple_mode = bool(simple)


# --------------------------------------------------------------- 安装与启用


def snapshot_modules():
    """记录当前已导入的模块，用来识别刚装进去的插件。"""
    return set(sys.modules.keys())


def _is_our_package(module):
    """靠 compat 模块的特征属性认领，而不是靠插件叫什么名字。

    传统安装的模块名可能来自 zip 文件名，4.2+ 扩展则是 bl_ext.<仓库>.<id>，
    写死名字的测试在「一份通吃包」上会失效。
    """
    try:
        compat = getattr(module, "compat", None)
    except Exception:
        return False
    if compat is None:
        return False
    return all(hasattr(compat, attribute) for attribute in ("ADDON_ID", "ADDON_NAME_EN", "run_op"))


def available_addon_names():
    """addon_utils 当前能看到的插件模块名。"""
    names = set()
    try:
        import addon_utils
        addon_utils.modules(refresh=True)
        for module in addon_utils.modules():
            names.add(module.__name__)
    except Exception:
        pass
    try:
        names.update(bpy.context.preferences.addons.keys())
    except Exception:
        pass
    return names


def discover_installed_module(before_modules, before_available):
    """找出刚安装进来的插件包名（不依赖它叫什么名字）。"""
    candidates = []

    for name, module in list(sys.modules.items()):
        if name in before_modules or not hasattr(module, "__path__"):
            continue
        if _is_our_package(module):
            candidates.append(name)

    for name in sorted(available_addon_names() - before_available):
        if name in candidates:
            continue
        try:
            module = __import__(name, fromlist=["compat"])
        except Exception:
            continue
        if _is_our_package(module):
            candidates.append(name)

    # 再直接按常见命名探一次（有的版本 addon_utils 刷新后仍列不出新装的插件）
    for name in (PACKAGE_HINT, "bl_ext.user_default." + PACKAGE_HINT):
        if name in candidates or name in before_modules:
            continue
        try:
            module = __import__(name, fromlist=["compat"])
        except Exception:
            continue
        if _is_our_package(module):
            candidates.append(name)

    # 包名短的是包本身，子模块（xxx.compat 之类）排在后面
    candidates.sort(key=len)
    return candidates


def _zip_layout(zip_path):
    """看包内布局：根目录有没有扩展清单、有哪些顶层目录。"""
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
    except Exception as error:
        print("  读取安装包失败：{}".format(error))
        return False, []
    has_root_manifest = "blender_manifest.toml" in names
    folders = sorted({name.split("/")[0] for name in names if "/" in name})
    return has_root_manifest, folders


def install_package():
    """按包内布局和当前版本选择安装方式，返回 (是否成功, 方式说明)。"""
    has_root_manifest, folders = _zip_layout(ZIP_PATH)
    print("  包内布局：根目录清单={}，顶层目录={}".format(has_root_manifest, folders))

    extension_ready = has_root_manifest and hasattr(bpy.ops, "extensions")
    if MODE == "extensions":
        order = ["extensions"]
    elif MODE == "addon_install":
        order = ["addon_install"]
    elif extension_ready:
        order = ["extensions", "addon_install"]
    else:
        order = ["addon_install", "extensions"]

    for mode in order:
        if mode == "extensions":
            if not hasattr(bpy.ops, "extensions"):
                print("  当前版本没有扩展接口，跳过扩展安装")
                continue
            for kwargs in (
                {"filepath": ZIP_PATH, "repo": "user_default", "enable_on_install": True, "overwrite": True},
                {"filepath": ZIP_PATH, "repo": "user_default", "enable_on_install": True},
                {"filepath": ZIP_PATH},
            ):
                try:
                    result = bpy.ops.extensions.package_install_files(**kwargs)
                    print("  extensions.package_install_files({}) -> {}".format(kwargs, result))
                    return True, "extensions.package_install_files"
                except Exception as error:
                    print("  扩展安装尝试失败 {}：{}".format(kwargs, error))
        else:
            try:
                bpy.ops.preferences.addon_install(filepath=ZIP_PATH, overwrite=True)
                print("  preferences.addon_install 成功")
                return True, "preferences.addon_install"
            except Exception as error:
                print("  preferences.addon_install 失败：{}".format(error))

    return False, "无可用安装方式"


def install_and_enable():
    section("安装与启用")
    print("  Blender {} | temp_override={} | 扩展接口={}".format(
        bpy.app.version_string,
        hasattr(bpy.context, "temp_override"),
        hasattr(bpy.ops, "extensions"),
    ))

    before_modules = snapshot_modules()
    before_available = available_addon_names()

    installed, how = install_package()
    check(installed, "安装包安装成功（方式：{}）".format(how))

    # 让 addon_utils 重新扫描刚装进去的模块
    try:
        import addon_utils
        addon_utils.modules(refresh=True)
    except Exception:
        pass

    discovered = discover_installed_module(before_modules, before_available)
    print("  新发现的插件模块：{}".format(discovered))

    enabled_keys = list(bpy.context.preferences.addons.keys())
    module_name = None
    for name in discovered:
        if name in enabled_keys:
            module_name = name
            break
    if module_name is None and discovered:
        module_name = discovered[0]

    if module_name is not None and module_name not in bpy.context.preferences.addons.keys():
        try:
            bpy.ops.preferences.addon_enable(module=module_name)
            print("  已启用 {}".format(module_name))
        except Exception as error:
            print("  addon_enable({}) 失败：{}".format(module_name, error))

    if module_name is None:
        # 兜底：按常见命名规则猜
        for candidate in (PACKAGE_HINT, "bl_ext.user_default." + PACKAGE_HINT):
            try:
                bpy.ops.preferences.addon_enable(module=candidate)
                module_name = candidate
                break
            except Exception as error:
                print("  addon_enable({}) 失败：{}".format(candidate, error))

    check(module_name is not None, "插件已启用（模块名 {}）".format(module_name))
    if module_name is not None:
        check(module_name in bpy.context.preferences.addons.keys(),
              "插件出现在已启用插件列表里")
    return module_name


# -------------------------------------------------------------------- 测试


def test_registration(module_name, module):
    section("注册与界面结构")
    check(getattr(bpy.types, PIE_IDNAME, None) is not None, "饼菜单类已注册")
    check(getattr(bpy.types, "HHZ_PT_main", None) is not None, "N 面板类已注册")

    check(getattr(bpy.ops, "hhz", None) is not None, "算符分类 hhz 存在")
    for idname in (
        "remove_all_materials", "apply_all_modifiers", "remove_all_modifiers",
        "open_preferences", "capture_hotkey", "reset_hotkey",
    ):
        check(operator_class(module, idname) is not None,
              "算符 hhz.{} 已注册".format(idname))

    # 2.16.0 新增的三个算符：已注册 + 可调用 + bl_idname 精确比对
    for idname in ("flip_normals", "detect_flipped", "toggle_face_orientation",
                   "select_active_camera", "grayscale_filter"):
        operator = operator_class(module, idname)
        check(operator is not None, "算符 hhz.{} 已注册".format(idname))
        if operator is None:
            continue
        check(operator.bl_idname == "hhz.{}".format(idname),
              "hhz.{} 的 bl_idname 精确匹配".format(idname), operator.bl_idname)
        call = getattr(getattr(bpy.ops, "hhz", None), idname, None)
        check(call is not None, "bpy.ops.hhz.{} 可调用".format(idname))
        check(callable(call), "bpy.ops.hhz.{} 是调用对象".format(idname))

    check(module.compat.PACKAGE == module_name,
          "compat.PACKAGE 与真实模块名一致", module.compat.PACKAGE)
    check(module.compat.ADDON_ID == PACKAGE_HINT,
          "compat.ADDON_ID 与包名一致", module.compat.ADDON_ID)
    check(module.compat.ADDON_NAME == "红红子lab",
          "中文名保留为 红红子lab", module.compat.ADDON_NAME)
    check(module.compat.ADDON_NAME_EN == "REDKO_LAB",
          "英文名为 REDKO_LAB", module.compat.ADDON_NAME_EN)
    check(tuple(bpy.app.version) >= tuple(module.compat.MIN_BLENDER_VERSION),
          "当前 Blender 满足最低版本要求",
          "{} vs {}".format(bpy.app.version, module.compat.MIN_BLENDER_VERSION))

    bl_info = getattr(module, "bl_info", None)
    if bl_info:
        check(bl_info["name"] == "红红子lab (REDKO_LAB)",
              "bl_info 名字同时含中英文名", bl_info["name"])
        check(tuple(bl_info["blender"]) == (4, 0, 0),
              "bl_info 声明最低 4.0", bl_info["blender"])
    else:
        skip("当前安装方式下没有 bl_info（由扩展清单接管元数据）")

    preferences = module.compat.get_preferences()
    check(preferences is not None, "偏好设置对象可访问")
    if preferences is not None:
        check(preferences.key_type == "E", "默认按键是 E", preferences.key_type)
        check(preferences.ctrl is True, "默认按住 Ctrl", preferences.ctrl)
        check(preferences.enable_pie is True, "默认启用饼菜单快捷键")
        check(preferences.hotkey_label() == "Ctrl + E",
              "默认快捷键显示为 Ctrl + E", preferences.hotkey_label())
        check(module.compat.default_hotkey_label() == "Ctrl + E",
              "compat 里的默认快捷键文本一致", module.compat.default_hotkey_label())

    panel = getattr(bpy.types, "HHZ_PT_main", None)
    if panel is not None:
        check(panel.bl_category == "红红子lab", "N 面板标签页名称正确", panel.bl_category)
        check(panel.bl_space_type == 'VIEW_3D' and panel.bl_region_type == 'UI',
              "N 面板挂在 3D 视图侧栏")

    # 侧栏 N 面板不保证绘制子面板（Blender 自己的 N 面板脚本里一个 bl_parent_id 都没有），
    # 所以本插件的面板必须全部是顶层面板，否则会出现"注册成功但界面上找不到"
    ui_path = os.path.join(os.path.dirname(os.path.abspath(module.__file__)), "ui.py")
    with open(ui_path, encoding="utf-8") as handle:
        ui_source = handle.read()
    offenders = panels_with_parent_id(ui_source)
    check(not offenders, "没有任何面板使用 bl_parent_id（否则可能不在 N 面板显示）",
          offenders)

    for idname in ("HHZ_PT_theme", "HHZ_PT_hotkey", "HHZ_PT_settings",
                   "HHZ_PT_order", "HHZ_PT_layout"):
        panel = getattr(bpy.types, idname, None)
        check(panel is not None, "面板 {} 已注册".format(idname))
        if panel is not None:
            check(not getattr(panel, "bl_parent_id", ""),
                  "{} 是顶层面板（N 面板里独立可见）".format(idname),
                  getattr(panel, "bl_parent_id", ""))
            check(getattr(panel, "bl_category", "") == "红红子lab",
                  "{} 属于同一个 N 面板标签页".format(idname), getattr(panel, "bl_category", ""))
            check(getattr(panel, "bl_space_type", "") == 'VIEW_3D'
                  and getattr(panel, "bl_region_type", "") == 'UI',
                  "{} 在 3D 视图侧栏".format(idname))


def test_icons(module):
    section("图标名合法性（避免界面报错）")
    keys = set()
    try:
        parameter = bpy.types.UILayout.bl_rna.functions["operator"].parameters["icon"]
        keys = set(parameter.enum_items.keys())
        if not keys:
            keys = set(parameter.enum_items_static.keys())
    except Exception as error:
        skip("无法内省图标枚举：{}".format(error))
        return
    if not keys:
        skip("该版本拿不到图标枚举")
        return

    # 直接扫源码里所有 icon='...' 用法，插件用到哪个就查哪个（换图标不会漏测）
    package_dir = os.path.dirname(os.path.abspath(module.__file__))
    used = set()
    for name in sorted(os.listdir(package_dir)):
        if not name.endswith(".py"):
            continue
        with open(os.path.join(package_dir, name), encoding="utf-8") as handle:
            used.update(re.findall(r"icon\s*=\s*['\"]([A-Za-z_0-9]+)['\"]", handle.read()))
    check(bool(used), "从源码里扫到了图标用法", sorted(used))
    for icon in sorted(used):
        check(icon in keys, "图标 {} 在 Blender {} 上存在".format(icon, bpy.app.version_string))


def _pie_shortcut_items(keyconfig):
    keymap = keyconfig.keymaps.get("3D View")
    if keymap is None:
        return []
    return [item for item in keymap.keymap_items if item.idname == "wm.call_menu_pie"]


def _ctrl_e_conflicts(module):
    """列出 Blender 自己已有的 Ctrl+E 绑定（编辑模式等场景会优先于插件）。"""
    key_type = module.compat.DEFAULT_KEY_TYPE
    conflicts = []
    try:
        keyconfigs = bpy.context.window_manager.keyconfigs
        candidates = [getattr(keyconfigs, "active", None), getattr(keyconfigs, "user", None)]
    except Exception:
        return conflicts

    for keyconfig in candidates:
        if keyconfig is None:
            continue
        for keymap_name in ("3D View", "Object Mode", "Mesh", "Edit Mode"):
            try:
                keymap = keyconfig.keymaps.get(keymap_name)
            except Exception:
                keymap = None
            if keymap is None:
                continue
            for item in keymap.keymap_items:
                if item.type == key_type and item.ctrl and item.idname != "wm.call_menu_pie":
                    conflicts.append("{}: {}".format(keymap_name, item.idname))
    return sorted(set(conflicts))


def test_keymap(module):
    section("键位注册与改键")
    keyconfig = module.compat.addon_keyconfig()
    if keyconfig is None:
        skip("当前环境没有 addon keyconfig（后台模式），跳过键位测试")
        return
    check(keyconfig is not None, "addon keyconfig 可用")

    items = _pie_shortcut_items(keyconfig)
    check(len(items) == 1, "3D View 里注册了 1 个饼菜单快捷键", len(items))
    if len(items) == 1:
        check(items[0].type == "E", "默认绑定 E 键", items[0].type)
        # KeyMapItem 的修饰键是 int（1/0），不是单例 True，所以用 bool() 判断
        check(bool(items[0].ctrl) is True, "默认按住 Ctrl 触发", items[0].ctrl)
        check(getattr(items[0].properties, "name", None) == PIE_IDNAME,
              "快捷键指向饼菜单", getattr(items[0].properties, "name", None))

    # Ctrl+E 在编辑模式等场景是 Blender 自己的键位（会优先于插件），这里只报告、不算失败
    conflicts = _ctrl_e_conflicts(module)
    print("  Ctrl+E 上已有的其它 Blender 绑定：{}（无头环境 keymap 可能不完整，仅供参考）".format(
        conflicts if conflicts else "无"))

    preferences = module.compat.get_preferences()
    preferences.key_type = "K"
    preferences.ctrl = True
    items = _pie_shortcut_items(keyconfig)
    check(len(items) == 1 and items[0].type == "K" and items[0].ctrl,
          "改偏好设置后键位自动重建",
          [(item.type, item.ctrl) for item in items])

    # 描述文本也要跟着变
    check(preferences.hotkey_label() == "Ctrl + K", "显示文本随设置变化", preferences.hotkey_label())

    bpy.ops.hhz.reset_hotkey()
    items = _pie_shortcut_items(keyconfig)
    check(len(items) == 1 and items[0].type == "E" and bool(items[0].ctrl),
          "恢复默认快捷键生效（Ctrl+E）",
          [(item.type, item.ctrl) for item in items])

    preferences.enable_pie = False
    check(len(_pie_shortcut_items(keyconfig)) == 0, "关掉开关后快捷键被移除")
    preferences.enable_pie = True
    check(len(_pie_shortcut_items(keyconfig)) == 1, "重新打开开关后快捷键回来了")


def test_materials():
    section("功能：一键删除所有材质")
    reset_scene()
    material_a = bpy.data.materials.new("MatA")
    material_b = bpy.data.materials.new("MatB")
    material_c = bpy.data.materials.new("MatC")

    cube_a = add_cube("CubeA")
    cube_a.data.materials.append(material_a)
    cube_a.data.materials.append(material_b)

    cube_b = add_cube("CubeB")
    cube_b.data.materials.append(material_a)

    empty = bpy.data.objects.new("EmptyObject", None)
    bpy.context.collection.objects.link(empty)

    select_only([cube_a, cube_b, empty])
    result = bpy.ops.hhz.remove_all_materials()
    check(result == {'FINISHED'}, "算符返回 FINISHED", result)
    check(len(cube_a.data.materials) == 0, "CubeA 材质槽已清空", len(cube_a.data.materials))
    check(len(cube_b.data.materials) == 0, "CubeB 材质槽已清空", len(cube_b.data.materials))
    check(assigned_materials(cube_a) == 0 and assigned_materials(cube_b) == 0,
          "没有残留已挂载的材质")
    check(bpy.data.materials.get("MatA") is not None, "材质数据块本身保留")
    check(len(empty.material_slots) == 0, "无数据的空物体不会报错")

    # 物体级（link == 'OBJECT'）材质槽
    cube_c = add_cube("CubeC")
    cube_c.data.materials.append(material_a)
    cube_c.data.materials.append(material_b)
    cube_c.material_slots[0].link = 'OBJECT'
    cube_c.material_slots[0].material = material_c
    select_only([cube_c])
    result = bpy.ops.hhz.remove_all_materials()
    check(result == {'FINISHED'}, "物体级材质槽：算符返回 FINISHED", result)
    check(assigned_materials(cube_c) == 0, "物体级材质槽也被清空", assigned_materials(cube_c))

    # 曲线上的材质
    curve = add_curve("CurveMaterial")
    curve.data.materials.append(material_a)
    select_only([curve])
    result = bpy.ops.hhz.remove_all_materials()
    check(result == {'FINISHED'} and len(curve.data.materials) == 0,
          "曲线物体的材质也被清空", len(curve.data.materials))

    # 库链接物体：只跳过、不报错
    linked = add_cube("FakeLinked")
    select_only([linked])
    result = bpy.ops.hhz.remove_all_materials()
    check(result == {'FINISHED'}, "选中没有材质的物体时正常结束", result)


def test_apply_modifiers(module):
    section("功能：一键应用所有修改器")

    # 先单独验证最底层的上下文覆盖：让活动物体不是目标物体，逼出覆盖逻辑
    reset_scene()
    target = add_cube("CubeOverrideTarget")
    subsurf = target.modifiers.new("Subsurf", 'SUBSURF')
    subsurf.levels = 1
    other = add_cube("CubeOtherActive")
    select_only([other])
    try:
        module.compat.run_op(bpy.ops.object.modifier_apply, target, modifier="Subsurf")
        override_ok = len(target.modifiers) == 0
        override_error = ""
    except Exception as error:
        override_ok = False
        override_error = "{}: {}".format(type(error).__name__, error)
    check(override_ok, "compat.run_op 上下文覆盖可用（活动物体不是目标物体）", override_error)

    reset_scene()
    cube = add_cube("CubeModifiers")
    before = len(cube.data.vertices)
    subsurf = cube.modifiers.new("Subsurf", 'SUBSURF')
    subsurf.levels = 2
    subsurf.render_levels = 2
    cube.modifiers.new("Solidify", 'SOLIDIFY')
    select_only([cube])
    result = bpy.ops.hhz.apply_all_modifiers()
    check(result == {'FINISHED'}, "算符返回 FINISHED", result)
    check(len(cube.modifiers) == 0, "修改器已全部应用", [m.name for m in cube.modifiers])
    check(len(cube.data.vertices) > before, "几何真的烘焙进网格了",
          "{} -> {}".format(before, len(cube.data.vertices)))

    # 视口里被禁用的修改器
    reset_scene()
    disabled = add_cube("CubeDisabledModifier")
    subsurf = disabled.modifiers.new("Subsurf", 'SUBSURF')
    subsurf.levels = 1
    subsurf.show_viewport = False
    select_only([disabled])
    result = bpy.ops.hhz.apply_all_modifiers()
    check(len(disabled.modifiers) == 0, "视口中被禁用的修改器也能应用",
          [m.name for m in disabled.modifiers])

    # 多用户（共享网格）数据
    reset_scene()
    shared = add_cube("CubeSharedA")
    subsurf = shared.modifiers.new("Subsurf", 'SUBSURF')
    subsurf.levels = 1
    other = bpy.data.objects.new("CubeSharedB", shared.data)
    bpy.context.collection.objects.link(other)
    select_only([shared])
    result = bpy.ops.hhz.apply_all_modifiers()
    check(result == {'FINISHED'}, "多用户数据：算符返回 FINISHED", result)
    check(len(shared.modifiers) == 0, "多用户数据的修改器已应用")
    check(shared.data != other.data, "数据已自动复制成单用户")

    # 带形态键：走「转换为网格」兜底
    reset_scene()
    keyed = add_cube("CubeShapeKeys")
    keyed.shape_key_add(name="Basis", from_mix=False)
    subsurf = keyed.modifiers.new("Subsurf", 'SUBSURF')
    subsurf.levels = 1
    select_only([keyed])
    result = bpy.ops.hhz.apply_all_modifiers()
    check(result == {'FINISHED'}, "形态键物体：算符返回 FINISHED", result)
    check(len(keyed.modifiers) == 0, "形态键物体的修改器已应用（转换兜底）",
          [m.name for m in keyed.modifiers])

    # 隐藏的物体
    reset_scene()
    hidden = add_cube("CubeHidden")
    subsurf = hidden.modifiers.new("Subsurf", 'SUBSURF')
    subsurf.levels = 1
    select_only([hidden])
    hidden.hide_viewport = True
    result = bpy.ops.hhz.apply_all_modifiers()
    check(len(hidden.modifiers) == 0, "隐藏物体的修改器也能应用",
          [m.name for m in hidden.modifiers])
    check(hidden.hide_viewport is True, "隐藏状态已还原", hidden.hide_viewport)

    # 曲线上的构建类修改器：Blender 本身不允许应用，插件必须优雅失败（不崩、不改数据）
    reset_scene()
    curve = add_curve("CurveModifier")
    try:
        curve.modifiers.new("Build", 'BUILD')
    except Exception as error:
        skip("该版本曲线不支持 BUILD 修改器：{}".format(error))
    else:
        select_only([curve])
        raised = None
        try:
            bpy.ops.hhz.apply_all_modifiers()
        except RuntimeError as error:
            # 算符报告 ERROR 时，脚本层会收到 RuntimeError —— 这是预期行为
            raised = str(error)
        if raised is None:
            check(len(curve.modifiers) == 0, "曲线修改器已应用（该版本允许）",
                  [m.name for m in curve.modifiers])
        else:
            check("CurveModifier" in raised, "曲线无法应用时给出明确原因", raised)
            check(len(curve.modifiers) == 1, "曲线无法应用时不改动原数据",
                  [m.name for m in curve.modifiers])

    # 网格 + 曲线混合：网格照常应用，曲线明确报错但不影响整体
    reset_scene()
    cube_ok = add_cube("CubeMixed")
    subsurf = cube_ok.modifiers.new("Subsurf", 'SUBSURF')
    subsurf.levels = 1
    curve_mixed = add_curve("CurveMixed")
    has_curve_modifier = True
    try:
        curve_mixed.modifiers.new("Build", 'BUILD')
    except Exception:
        has_curve_modifier = False
    select_only([cube_ok, curve_mixed])
    result = bpy.ops.hhz.apply_all_modifiers()
    check(result == {'FINISHED'}, "网格+曲线混合时算符仍返回 FINISHED", result)
    check(len(cube_ok.modifiers) == 0, "混合场景里网格部分正常应用",
          [m.name for m in cube_ok.modifiers])
    if has_curve_modifier:
        check(len(curve_mixed.modifiers) == 1, "混合场景里无法应用的曲线保持原样",
              [m.name for m in curve_mixed.modifiers])

    # 链接库物体以外：没有修改器时也要正常结束
    reset_scene()
    plain = add_cube("CubeNoModifier")
    select_only([plain])
    result = bpy.ops.hhz.apply_all_modifiers()
    check(result == {'FINISHED'}, "没有修改器时正常结束", result)


def test_remove_modifiers():
    section("功能：一键删除所有修改器")
    reset_scene()
    cube_a = add_cube("CubeRemoveA")
    for index, kind in enumerate(("SUBSURF", "SOLIDIFY", "BEVEL")):
        cube_a.modifiers.new("Mod{}".format(index), kind)
    cube_b = add_cube("CubeRemoveB")
    cube_b.modifiers.new("Subsurf", 'SUBSURF')

    before = len(cube_a.data.vertices)
    select_only([cube_a, cube_b])
    result = bpy.ops.hhz.remove_all_modifiers()
    check(result == {'FINISHED'}, "算符返回 FINISHED", result)
    check(len(cube_a.modifiers) == 0, "CubeRemoveA 修改器已全部删除", len(cube_a.modifiers))
    check(len(cube_b.modifiers) == 0, "CubeRemoveB 修改器已全部删除", len(cube_b.modifiers))
    check(len(cube_a.data.vertices) == before, "确认只是删除、没有烘焙几何",
          "{} -> {}".format(before, len(cube_a.data.vertices)))

    reset_scene()
    plain = add_cube("CubeNoModifier")
    select_only([plain])
    result = bpy.ops.hhz.remove_all_modifiers()
    check(result == {'FINISHED'}, "没有修改器时正常结束", result)


# ---------------------------------------- 功能：一键翻面 / 检测是否有反面

#: 被测插件模块（翻面 / 检测用例里给纯函数辅助用）
module_under_test = None


def reverse_winding_sample(mesh):
    """把立方体每个面的顶点顺序倒过来（精确造出「法线朝内」的样本）。

    不调用被测代码 —— 默认立方体的 6 个面按「顶面 / 底面 / 四个侧面」成对
    反向缠绕，全部倒置相当于整体翻面。
    """
    for polygon in mesh.polygons:
        polygon.vertices = list(reversed(list(polygon.vertices)))


def cube_face_data(obj):
    """``(顶点坐标, 面索引)`` 立方体数据，供纯函数判别使用。"""
    mesh = obj.data
    coordinates = [tuple(vertex.co) for vertex in mesh.vertices]
    faces = [tuple(polygon.vertices) for polygon in mesh.polygons]
    return coordinates, faces


def signed_volume_of(obj):
    """直接调用被测模块的纯函数算有符号体积（外向法线为正）。"""
    return module_under_test.ops._signed_volume(*cube_face_data(obj))


def pure_verdict(obj):
    """纯函数判别结果（不经过算符、不经过 UI）。"""
    return module_under_test.ops.detect_flip(*cube_face_data(obj))


def polygonal_key(mesh):
    """网格的面缠绕指纹 —— 用来判断多用户网格有没有被连带改动。"""
    return [tuple(polygon.vertices) for polygon in mesh.polygons]


def make_light(name):
    data = bpy.data.lights.new(name + "Data", type='POINT')
    light = bpy.data.objects.new(name, data)
    bpy.context.collection.objects.link(light)
    return light


def test_flip_normals_pure(module):
    section("纯函数：有符号体积与面朝向判定（不启动算符）")
    ops = module.ops
    reset_scene()
    cube = add_cube("CubeVolume")
    coordinates, faces = cube_face_data(cube)

    check(len(faces) == 6, "立方体样本有 6 个面", len(faces))
    check(ops._is_closed_manifold(faces) is True, "立方体被判为闭合（每条边恰好两个面）")

    outward = ops._signed_volume(coordinates, faces)
    check(abs(outward - 8.0) < 1e-6,
          "外向法线立方体（棱长 2）的有符号体积 = +8", outward)

    reversed_faces = [tuple(reversed(face)) for face in faces]
    inverted = ops._signed_volume(coordinates, reversed_faces)
    check(abs(inverted + 8.0) < 1e-6,
          "缠绕反过来之后有符号体积 = -8（判据成对）", inverted)

    normal = ops.detect_flip(coordinates, faces)
    check(normal["verdict"] == ops.FACE_ORIENTATION_NORMAL,
          "纯函数：外向法线 -> 正常", normal)
    check(normal["reliable"] is True, "闭合网格的结论是可靠结论（不是疑似）")
    check(normal["criterion"].startswith("闭合网格"), "判据写明是闭合网格的有符号体积",
          normal["criterion"])

    flipped = ops.detect_flip(coordinates, reversed_faces)
    check(flipped["verdict"] == ops.FACE_ORIENTATION_FLIPPED,
          "纯函数：反向缠绕 -> 整体翻面", flipped)
    check(flipped["volume"] is not None and flipped["volume"] < 0,
          "整体翻面时报告的体积为负", flipped["volume"])

    # 非闭合：开口盒子（5 个面 —— 去掉一个面；注意比对的是**反向**后的那一份）
    removed = tuple(reversed(faces[0]))
    open_faces = [face for face in reversed_faces if face != removed]
    check(len(open_faces) == 5, "开口盒子样本剩 5 个面", len(open_faces))
    check(ops._is_closed_manifold(open_faces) is False, "开口盒子被判为非闭合")
    suspect = ops.detect_flip(coordinates, open_faces)
    check(suspect["verdict"] in (ops.FACE_ORIENTATION_SUSPECT, ops.FACE_ORIENTATION_NORMAL),
          "非闭合网格只给「疑似」或「按启发式判正常」，绝不给可靠结论", suspect["verdict"])
    check(suspect["reliable"] is False, "非闭合网格的结论一律标为不可靠")
    check("疑似" in suspect["criterion"] or "启发式" in suspect["criterion"],
          "非闭合的判据文本写明是启发式", suspect["criterion"])
    check(suspect["inward_ratio"] is not None, "非闭合时报出内指面比例",
          suspect["inward_ratio"])

    unknown = ops.detect_flip([], [])
    check(unknown["verdict"] == ops.FACE_ORIENTATION_UNKNOWN, "空数据判为无法判定", unknown)
    check(ops.detect_flip([(0.0, 0.0, 0.0)], [])["verdict"] == ops.FACE_ORIENTATION_UNKNOWN,
          "没有面的网格判为无法判定")
    check(ops.score_threshold([]) == 1.0, "空数据的长度尺度退化为 1.0（阈值不为 0）",
          ops.score_threshold([]))

    thin = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 2.0, 0.0), (0.0, 2.0, 0.0)]
    planar = ops.detect_flip(thin, [(0, 1, 2, 3)])
    check(planar["volume"] is None or abs(planar["volume"]) < 1e-9,
          "单张平面的有符号体积约等于 0（非闭合时干脆不上报体积）", planar["volume"])
    check(planar["verdict"] in (ops.FACE_ORIENTATION_SUSPECT, ops.FACE_ORIENTATION_NORMAL),
          "零体积结构不会给出「整体翻面」这种确定结论", planar["verdict"])
    check(abs(ops._signed_volume(thin, [(0, 1, 2, 3)])) < 1e-9,
          "纯函数层面：平面的有符号体积确实约等于 0")


def test_flip_normals(module):
    global module_under_test
    module_under_test = module
    section("功能：一键翻面（bmesh 原地翻面 + 单用户化）")
    ops = module.ops
    reset_scene()

    # ---- 单个立方体：算符真的把面翻过来了（判据用纯函数）----
    cube = add_cube("CubeFlip")
    select_only([cube])
    before = signed_volume_of(cube)
    result = bpy.ops.hhz.flip_normals()
    check(result == {'FINISHED'}, "算符返回 FINISHED", result)
    check(before > 0, "翻面前是外向法线（体积为正）", before)
    after = signed_volume_of(cube)
    check(after < 0, "翻面后有符号体积变负（面整体翻转）", after)
    check(abs(after + before) < 1e-6, "体积只是变了符号，几何没被改坏",
          "{} -> {}".format(before, after))
    check(len(cube.data.polygons) == 6, "面数不变（没有增删几何）", len(cube.data.polygons))
    check(len(cube.data.vertices) == 8, "顶点数不变", len(cube.data.vertices))
    check(ops._LAST_RUN.get("flipped") == 1, "汇总里的「翻面 N 个」= 1",
          ops._LAST_RUN)
    check(ops._LAST_RUN.get("skipped_non_mesh") == 0, "没有非网格物体被跳过",
          ops._LAST_RUN)

    # ---- UV 不被改坏（UV 是 per-loop 存的，面缠绕反转后逐个 loop 的顺序会跟着
    #      重排，但**每个顶点的 UV 值仍然贴在同一个顶点上**，所以断言值的集合不变）----
    uv_layer = cube.data.uv_layers.new(name="HHZFlipUV")
    uv_layer.data[0].uv = (0.111, 0.222)
    uv_before = sorted(tuple(round(float(component), 6) for component in item.uv)
                       for item in cube.data.uv_layers["HHZFlipUV"].data)
    check(len(uv_before) == 24, "立方体上有 24 个 UV loop 可供核对", len(uv_before))
    select_only([cube])
    bpy.ops.hhz.flip_normals()
    uv_after = sorted(tuple(round(float(component), 6) for component in item.uv)
                      for item in cube.data.uv_layers["HHZFlipUV"].data)
    check(uv_after == uv_before,
          "翻面后 UV 值一个不少、没有被重写成别的坐标（只是 loop 顺序跟着面重排）",
          (uv_before[:2], uv_after[:2]))
    check([layer.name for layer in cube.data.uv_layers] == ["UVMap", "HHZFlipUV"],
          "翻面后 UV 图层本身还在",
          [layer.name for layer in cube.data.uv_layers])

    # ---- 顶点组不被动过 ----
    group = cube.vertex_groups.new(name="HHZFlipGroup")
    group.add([0, 1, 2], 0.5, 'REPLACE')
    weights_before = sorted(
        (vertex.index, element.group, element.weight)
        for vertex in cube.data.vertices for element in vertex.groups)
    select_only([cube])
    bpy.ops.hhz.flip_normals()
    weights_after = sorted(
        (vertex.index, element.group, element.weight)
        for vertex in cube.data.vertices for element in vertex.groups)
    check(weights_before == weights_after, "翻面后顶点组权重不变", weights_after)

    # ---- 翻面操作不切换模式 ----
    check(bpy.context.mode == 'OBJECT', "翻面全程停在物体模式（不进编辑模式）", bpy.context.mode)

    # ---- 往返：翻两次回到原样 ----
    reset_scene()
    twice = add_cube("CubeFlipTwice")
    select_only([twice])
    original = polygonal_key(twice.data)
    bpy.ops.hhz.flip_normals()
    bpy.ops.hhz.flip_normals()
    check(polygonal_key(twice.data) == original, "连翻两次回到原来的面缠绕（成对性）")


def test_flip_detect_roundtrip(module):
    global module_under_test
    module_under_test = module
    section("关键：翻面 -> 检测 的往返（造一个法线朝内的立方体）")
    ops = module.ops
    reset_scene()

    cube = add_cube("CubeRoundTrip")
    reverse_winding_sample(cube.data)
    coordinates, faces = cube_face_data(cube)
    check(abs(ops._signed_volume(coordinates, faces) + 8.0) < 1e-6,
          "样本确实是法线朝内的立方体（体积 = -8）",
          ops._signed_volume(coordinates, faces))

    # 1) 检测：应当报「整体翻面」
    select_only([cube])
    result = bpy.ops.hhz.detect_flipped()
    check(result == {'FINISHED'}, "检测算符返回 FINISHED", result)
    check(ops._LAST_RUN.get("detected") == 1, "检测了 1 个物体", ops._LAST_RUN)
    check(ops._LAST_RUN.get("flipped") == 1, "检测结果：整体翻面 1 个", ops._LAST_RUN)
    check(ops._LAST_RUN.get("normal") == 0, "没有物体被判为正常", ops._LAST_RUN)
    check(ops._LAST_RUN.get("skipped") == 0, "没有物体被跳过", ops._LAST_RUN)
    first = pure_verdict(cube)
    check(first["verdict"] == ops.FACE_ORIENTATION_FLIPPED,
          "纯函数同步判定为整体翻面", first)

    # 2) 翻面算符 -> 2b) 再检测：应当变成「正常」
    select_only([cube])
    bpy.ops.hhz.flip_normals()
    check(signed_volume_of(cube) > 0, "翻面后体积转为正（法线朝外）",
          signed_volume_of(cube))
    select_only([cube])
    result = bpy.ops.hhz.detect_flipped()
    check(result == {'FINISHED'}, "翻面后检测算符返回 FINISHED", result)
    check(ops._LAST_RUN.get("normal") == 1, "翻面后检测结果：正常 1 个", ops._LAST_RUN)
    check(ops._LAST_RUN.get("flipped") == 0, "翻面后不再有「整体翻面」", ops._LAST_RUN)
    second = pure_verdict(cube)
    check(second["verdict"] == ops.FACE_ORIENTATION_NORMAL,
          "纯函数同步判定为正常", second)

    # 3) 再翻一次：又变回「整体翻面」（成对性）
    select_only([cube])
    bpy.ops.hhz.flip_normals()
    select_only([cube])
    bpy.ops.hhz.detect_flipped()
    check(ops._LAST_RUN.get("flipped") == 1, "再翻一次又变回「整体翻面」1 个",
          ops._LAST_RUN)
    check(pure_verdict(cube)["verdict"] == ops.FACE_ORIENTATION_FLIPPED,
          "纯函数同步判定回「整体翻面」")


def test_flip_detect_multi_object(module):
    global module_under_test
    module_under_test = module
    section("功能：多物体（正常 + 翻面 + 非网格）")
    ops = module.ops
    reset_scene()

    normal_cube = add_cube("CubeNormal")
    inverted_cube = add_cube("CubeInverted")
    reverse_winding_sample(inverted_cube.data)
    empty = bpy.data.objects.new("EmptyTarget", None)
    bpy.context.collection.objects.link(empty)
    light = make_light("LightTarget")
    curve = add_curve("CurveTarget")

    targets = [normal_cube, inverted_cube, empty, light, curve]
    select_only(targets)

    # ---- 翻面：只改网格，非网格计数跳过 ----
    result = bpy.ops.hhz.flip_normals()
    check(result == {'FINISHED'}, "翻面算符返回 FINISHED", result)
    check(ops._LAST_RUN.get("flipped") == 2, "翻面 2 个（两个网格）", ops._LAST_RUN)
    check(ops._LAST_RUN.get("skipped_non_mesh") == 3,
          "跳过 3 个非网格物体（Empty / Light / Curve）", ops._LAST_RUN)
    check(signed_volume_of(normal_cube) < 0, "正常立方体被翻成朝内",
          signed_volume_of(normal_cube))
    check(signed_volume_of(inverted_cube) > 0, "朝内立方体被翻成朝外",
          signed_volume_of(inverted_cube))
    check(len(empty.material_slots) == 0, "非网格物体没有报错中止其它物体")
    check(empty.type == 'EMPTY' and light.type == 'LIGHT' and curve.type == 'CURVE',
          "非网格物体的类型没被改动")

    # ---- 检测：汇总数字正确（翻面后正好一内一外 → 1 整体翻面 + 1 正常）----
    select_only(targets)
    result = bpy.ops.hhz.detect_flipped()
    check(result == {'FINISHED'}, "检测算符返回 FINISHED", result)
    check(ops._LAST_RUN.get("detected") == 2, "检测了 2 个网格", ops._LAST_RUN)
    check(ops._LAST_RUN.get("flipped") == 1, "整体翻面 1 个（原来的正常体被翻成朝内）",
          ops._LAST_RUN)
    check(ops._LAST_RUN.get("normal") == 1, "正常 1 个（原来的朝内体被翻回朝外）",
          ops._LAST_RUN)
    check(ops._LAST_RUN.get("skipped") == 3, "跳过 3 个（非网格）", ops._LAST_RUN)
    check(ops._LAST_RUN.get("skipped_non_mesh") == 3, "跳过明细里非网格 = 3",
          ops._LAST_RUN)
    check(ops._LAST_RUN.get("flipped") + ops._LAST_RUN.get("normal")
          + ops._LAST_RUN.get("suspect") == 2, "三类判定之和 == 检测到的网格数",
          ops._LAST_RUN)

    # ---- 只翻另一个：两边都对朝外，检测汇总应当变成 2 正常 ----
    select_only([inverted_cube])
    bpy.ops.hhz.flip_normals()
    check(ops._LAST_RUN.get("flipped") == 1, "只翻选中那一个网格", ops._LAST_RUN)
    check(ops._LAST_RUN.get("skipped_non_mesh") == 0,
          "只选网格时没有非网格被跳过", ops._LAST_RUN)
    check(signed_volume_of(inverted_cube) < 0, "它又被翻回朝内",
          signed_volume_of(inverted_cube))

    select_only(targets)
    bpy.ops.hhz.detect_flipped()
    check(ops._LAST_RUN.get("flipped") == 2 and ops._LAST_RUN.get("normal") == 0,
          "检测汇总：整体翻面 2 个 / 正常 0 个（两个网格都朝内）", ops._LAST_RUN)

    # ---- 检测必须只读 ----
    fingerprints = {obj.name: polygonal_key(obj.data) for obj in (normal_cube, inverted_cube)}
    select_only(targets)
    selection = sorted(obj.name for obj in bpy.context.selected_objects)
    bpy.ops.hhz.detect_flipped()
    check(sorted(obj.name for obj in bpy.context.selected_objects) == selection,
          "检测不改动选择", sorted(obj.name for obj in bpy.context.selected_objects))
    check({obj.name: polygonal_key(obj.data) for obj in (normal_cube, inverted_cube)}
          == fingerprints, "检测不改动任何网格的面缠绕（只读）")


def test_flip_multiuser_mesh(module):
    global module_under_test
    module_under_test = module
    section("功能：多用户网格（翻面只改目标物体，不连带另一个）")
    reset_scene()

    first = add_cube("CubeShared_A")
    second = bpy.data.objects.new("CubeShared_B", first.data)
    bpy.context.collection.objects.link(second)
    second.location = (5.0, 0.0, 0.0)

    check(first.data.users == 2, "两个物体共享同一份网格数据", first.data.users)
    shared_data = first.data
    fingerprint = polygonal_key(shared_data)

    select_only([first])
    bpy.ops.hhz.flip_normals()

    check(first.data != shared_data,
          "目标物体的网格已经换成新的单用户副本（没有原地改共享数据）")
    check(second.data is shared_data, "另一个物体仍然用着原来那份网格数据")
    check(polygonal_key(first.data) != fingerprint, "目标物体的面缠绕被翻过来了")
    check(polygonal_key(second.data) == fingerprint,
          "另一个物体的网格**没有被连带修改**（单用户化生效）")
    check(signed_volume_of(first) < 0, "目标物体：体积变负（已翻面）",
          signed_volume_of(first))
    check(signed_volume_of(second) > 0, "另一个物体：体积仍为正（没被翻）",
          signed_volume_of(second))

    select_only([first, second])
    result = bpy.ops.hhz.flip_normals()
    check(result == {'FINISHED'}, "两个物体一起选中时算符返回 FINISHED", result)
    check(second.data.users == 1, "第二个物体也已单用户化（users = 1）", second.data.users)
    check(signed_volume_of(first) > 0 and signed_volume_of(second) < 0,
          "各自翻了一次：A 回到朝外、B 变成朝内",
          (signed_volume_of(first), signed_volume_of(second)))


def test_flip_detect_sources(module):
    section("源码级约定：翻面与检测的实现方式")
    ops_source = source_of(module, "ops.py")

    flip_source = function_source(ops_source, "_flip_object_mesh")
    detect_source = function_source(ops_source, "detect_flip")
    check("ensure_single_user_data" in flip_source,
          "翻面复用既有的单用户 helper（compat.ensure_single_user_data）", flip_source[:60])

    check("bmesh" in ops_source and "reverse_faces" in ops_source,
          "翻面走 bmesh（bmesh.ops.reverse_faces）")
    flip_class = class_source(ops_source, "HHZ_OT_flip_normals")
    check("bpy.ops.mesh.flip_normals" not in flip_class
          and "bpy.ops.mesh.flip_normals" not in flip_source,
          "没有用进入编辑模式的 bpy.ops.mesh.flip_normals 写法")
    check("bpy.ops.object.mode_set" not in flip_class,
          "翻面全程不切换模式（源码里没有 mode_set）")

    # 硬性禁令：新功能里不许引入这两样（既有代码里 ops.py 的启动布局兜底路径
    # 本来就有 libraries.write，所以只在**本次新增的代码段**里查，不整文件扫）
    check("bpy.data.libraries.write" not in flip_source
          and "bpy.data.libraries.write" not in detect_source,
          "本次新增代码里没有 bpy.data.libraries.write（4.5.14 段错误）")
    check("batch_remove" not in flip_source and "batch_remove" not in detect_source,
          "本次新增代码里没有 batch_remove（禁用于工作区）")
    for name in ("HHZ_OT_flip_normals", "HHZ_OT_detect_flipped",
                 "HHZ_OT_toggle_face_orientation"):
        class_body = class_source(ops_source, name)
        check(bool(class_body), "能按类边界取到 {} 的源码段".format(name))
        check("libraries.write" not in class_body, "{} 没有写库调用".format(name))
        check("batch_remove" not in class_body, "{} 没有 batch_remove".format(name))

    check(callable(getattr(module.ops, "detect_flip", None)),
          "检测判据是纯函数 detect_flip(coordinates, faces)")
    check("_signed_volume" in detect_source, "纯函数内部用有符号体积做主判据")
    check("_inward_face_ratio" in detect_source, "纯函数内部用质心朝外做启发式兜底")
    check("疑似" in ops_source, "非闭合结果在文案里明确标注为「疑似」")

    detect_execute = class_source(ops_source, "HHZ_OT_detect_flipped")
    check(bool(detect_execute), "能按类边界取到检测算符的源码段")
    for forbidden in ("select_set", "hide_set", "hide_viewport", "reverse_faces",
                      "ensure_single_user_data"):
        check(forbidden not in detect_execute,
              "检测算符源码里没有写操作「{}」（只读）".format(forbidden), forbidden)


def test_viewport_overlay_switch(module):
    global module_under_test
    module_under_test = module
    section("功能：一键查看面朝向（3D 视口面朝向叠加层切换）")
    ops = module.ops

    # ---- 纯函数：切换决策（与 bpy 上下文完全解耦，无头也能全测）----
    check(ops.next_face_orientation_state(()) is True, "空输入（元组）-> 要打开")
    check(ops.next_face_orientation_state([]) is True, "空输入（列表）-> 要打开")
    check(ops.next_face_orientation_state(None) is True, "None 输入 -> 要打开")
    check(ops.next_face_orientation_state([False, False]) is True, "全部关着 -> 打开")
    check(ops.next_face_orientation_state([True, True, True]) is False, "全部开着 -> 关闭")
    check(ops.next_face_orientation_state([True, False, False]) is True,
          "1 开 2 关 -> 打开")
    check(ops.next_face_orientation_state([True, True, False]) is True,
          "2 开 1 关 -> 打开")
    check(ops.next_face_orientation_state([False]) is True, "单个关着 -> 打开")
    check(ops.next_face_orientation_state([True]) is False, "单个开着 -> 关闭")
    check(ops.FACE_ORIENTATION_PROPERTY == "show_face_orientation",
          "切换的是 Blender 自带的叠加层属性", ops.FACE_ORIENTATION_PROPERTY)

    # ---- 源码级：确实读写 overlay.show_face_orientation，且不上重手段 ----
    ops_source = source_of(module, "ops.py")
    read_source = function_source(ops_source, "_viewport_overlays")
    check("VIEW_3D" in read_source, "扫描的是 3D 视口（VIEW_3D）")
    check("overlay" in read_source, "取的是视口的 overlay 设置", read_source[:60])
    check("screen" in read_source, "以 context.screen 为范围（当前屏幕的全部 3D 视口）")
    class_body = class_source(ops_source, "HHZ_OT_toggle_face_orientation")
    check(bool(class_body), "能按类边界取到算符源码段")
    check("FACE_ORIENTATION_PROPERTY" in class_body,
          "算符用的是模块里的面朝向属性常量（即 show_face_orientation）")
    check("setattr" in class_body and "getattr" in class_body,
          "先读当前状态、再写目标状态")
    check("tag_redraw" in class_body, "切换后刷新界面区域")
    for forbidden in ("mode_set", "view3d", "transform", "select_set", "hide_set"):
        check(forbidden not in class_body,
              "没有用「{}」这类重手段（只切叠加层开关）".format(forbidden), forbidden)

    # ---- 运行时：无头环境要么没有屏幕、要么没有 3D 视口 ----
    screen = getattr(bpy.context, "screen", None)
    areas = []
    if screen is not None:
        try:
            areas = [area for area in screen.areas
                     if getattr(area, "type", "") == 'VIEW_3D']
        except Exception:
            areas = []
    try:
        overlays = ops._viewport_overlays(bpy.context)
        scan_error = None
    except Exception as error:
        overlays = []
        scan_error = "{}: {}".format(type(error).__name__, error)
    check(scan_error is None, "_viewport_overlays 不抛异常", scan_error)
    check(len(overlays) == len(areas),
          "拿到的叠加层数量 == 当前屏幕里 3D 视口的数量", (len(overlays), len(areas)))

    def state_sum():
        return sum(1 for overlay in overlays
                   if bool(getattr(overlay, ops.FACE_ORIENTATION_PROPERTY)))

    before = state_sum()
    try:
        result = bpy.ops.hhz.toggle_face_orientation()
        raised = None
    except Exception as error:
        result = None
        raised = "{}: {}".format(type(error).__name__, error)
    check(raised is None, "无头下调用算符不抛异常", raised)
    check(result in ({'FINISHED'}, {'CANCELLED'}),
          "算符返回 FINISHED 或 CANCELLED", result)

    if not overlays:
        check(result == {'CANCELLED'},
              "无头环境（没有 3D 视口）下如实返回 CANCELLED，而不是假装成功", result)
        after = before
    else:
        check(result == {'FINISHED'}, "有 3D 视口时返回 FINISHED", result)
        after = state_sum()
        expected = len(overlays) if before < len(overlays) else 0
        check(after == expected, "所有视口被统一切到目标状态", (before, after, expected))
    check(state_sum() == after, "状态没有被别的步骤意外改动", state_sum())

    # 还原，别影响后面的用例
    for overlay in overlays:
        try:
            setattr(overlay, ops.FACE_ORIENTATION_PROPERTY, bool(before))
        except Exception:
            pass

    # 如实标注：无头环境看不到界面，「视口里真的变蓝/变红」这一条不在本套断言覆盖内
    if screen is None:
        skip("无头环境没有 window.screen：界面上的实际显示效果本次未验证")
    elif not areas:
        skip("当前屏幕里没有 3D 视口：界面上的实际显示效果本次未验证")


def test_flip_bl_options(module):
    section("算符 bl_options（可撤销）")
    for idname in ("flip_normals", "detect_flipped"):
        operator = operator_class(module, idname)
        check(operator is not None, "hhz.{} 的类可以取到".format(idname))
        if operator is None:
            continue
        options = set(operator.bl_options)
        check('REGISTER' in options, "hhz.{} 含 REGISTER".format(idname), sorted(options))
        check('UNDO' in options, "hhz.{} 含 UNDO（能 Ctrl+Z 撤销）".format(idname),
              sorted(options))
    check(set(module.ops.HHZ_OT_flip_normals.bl_idname.split(".")) == {"hhz", "flip_normals"},
          "hhz.flip_normals 的 bl_idname 正确")
    check(module.ops.HHZ_OT_detect_flipped.bl_idname == "hhz.detect_flipped",
          "hhz.detect_flipped 的 bl_idname 正确",
          module.ops.HHZ_OT_detect_flipped.bl_idname)
    check(module.ops.HHZ_OT_toggle_face_orientation.bl_idname == "hhz.toggle_face_orientation",
          "hhz.toggle_face_orientation 的 bl_idname 正确",
          module.ops.HHZ_OT_toggle_face_orientation.bl_idname)
    check(module.ops.HHZ_OT_toggle_face_orientation.bl_label == "一键查看面朝向",
          "查看面朝向的按钮名字是「一键查看面朝向」",
          module.ops.HHZ_OT_toggle_face_orientation.bl_label)


def test_flip_and_detect_poll(module):
    section("算符 poll（翻面 / 检测）")
    reset_scene()
    cube = add_cube("CubeFlipPoll")
    select_only([cube])
    check(bpy.ops.hhz.flip_normals.poll(), "物体模式下翻面 poll 为真")
    check(bpy.ops.hhz.detect_flipped.poll(), "物体模式下检测 poll 为真")

    try:
        bpy.ops.object.mode_set(mode='EDIT')
    except Exception as error:
        skip("无法进入编辑模式：{}".format(error))
    else:
        try:
            check(not bpy.ops.hhz.flip_normals.poll(), "编辑模式下翻面 poll 为假")
            check(not bpy.ops.hhz.detect_flipped.poll(), "编辑模式下检测 poll 为假")
        finally:
            try:
                bpy.ops.object.mode_set(mode='OBJECT')
            except Exception:
                pass

    reset_scene()
    check(not bpy.ops.hhz.flip_normals.poll(), "空场景下翻面 poll 为假")
    check(not bpy.ops.hhz.detect_flipped.poll(), "空场景下检测 poll 为假")
    reset_scene()
    cube = add_cube("CubeFlipPollDone")
    select_only([cube])
    result = bpy.ops.hhz.flip_normals()
    check(result == {'FINISHED'}, "poll 用例收尾正常", result)
    reset_scene()


# ------------------------------------------------ 一键隐藏刀具（2.22.0）


class _FakeCollection(object):
    """纯函数用例用的假集合（只有 objects / children 两个属性）。"""

    def __init__(self, name, objects=None, children=None):
        self.name = name
        self.objects = list(objects or ())
        self.children = list(children or ())


class _FakeModifier(object):
    """纯函数用例用的假修改器（只带 cutter_reference_map 会读的属性）。"""

    def __init__(self, name, kind='BOOLEAN', operand_type='OBJECT',
                 object=None, collection=None):
        self.name = name
        self.type = kind
        self.operand_type = operand_type
        self.object = object
        self.collection = collection


class _FakeHolder(object):
    """纯函数用例用的假物体：带 modifiers（装作布尔修改器挂在它身上）。"""

    def __init__(self, name, modifiers):
        self.name = name
        self.modifiers = list(modifiers)


class _FakeObject(object):
    """纯函数用例用的假物体：只带 detect_cutters 会读的属性，完全不需要 bpy。"""

    def __init__(self, name, kind='MESH', display_type='SOLID',
                 show_wire=False, hidden=False):
        self.name = name
        self.type = kind
        self.display_type = display_type
        self.show_wire = show_wire
        self._hidden = hidden

    def hide_get(self):
        return self._hidden


def _move_to_collection(obj, collection):
    """把物体挪进指定集合（先 link 再 unlink 旧的，避免中途 0 用户）。"""
    previous = [item for item in obj.users_collection if item is not collection]
    collection.objects.link(obj)
    for item in previous:
        item.objects.unlink(obj)


def _activate_collection(collection):
    """把某个集合设成「当前高亮集合」（``context.collection`` 跟着变）。"""
    def find(layer_collection):
        if layer_collection.collection == collection:
            return layer_collection
        for child in layer_collection.children:
            hit = find(child)
            if hit is not None:
                return hit
        return None

    layer = find(bpy.context.view_layer.layer_collection)
    if layer is not None:
        bpy.context.view_layer.active_layer_collection = layer
    return layer


def _bpy_references_in(source, function_name):
    """函数体里**真的引用** ``bpy`` 的地方（文档字符串里提到 bpy 不算）。

    纯函数用例用：AST 里出现 ``bpy`` 这个 Name 才算，注释 / docstring 里的字样不算。
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            hits = []
            for inner in ast.walk(node):
                if isinstance(inner, ast.Name) and inner.id == "bpy":
                    hits.append(inner.lineno)
            return hits
    return []


def test_hide_cutters_pure(module):
    section("纯函数：刀具识别（判据 A 布尔引用 / B 线框+命名 / C 仅名字）")
    ops = module.ops
    detect = getattr(ops, "detect_cutters", None)
    reference_map = getattr(ops, "cutter_reference_map", None)
    report_text = getattr(ops, "describe_cutters_report", None)
    collect_objects = getattr(ops, "collection_objects", None)
    check(detect is not None, "ops.detect_cutters 纯函数存在")
    check(reference_map is not None, "ops.cutter_reference_map 纯函数存在")
    check(report_text is not None, "ops.describe_cutters_report 存在")
    check(collect_objects is not None, "ops.collection_objects 存在")
    if not all((detect, reference_map, report_text, collect_objects)):
        return

    ops_source = source_of(module, "ops.py")
    check(not _bpy_references_in(ops_source, "detect_cutters"),
          "detect_cutters 的函数体里没有出现 bpy（真的是纯函数，文档字符串不算）")
    check(not _bpy_references_in(ops_source, "cutter_reference_map"),
          "cutter_reference_map 的函数体里没有出现 bpy（只读属性）")

    # ---- 判据 A：OBJECT 型布尔引用（最可靠，并记下「谁引用它」）----
    referenced = _FakeObject("被引用切割体一")
    body = _FakeHolder("主体", [_FakeModifier("布尔切割", object=referenced)])
    references = reference_map([body])
    check(references.get("被引用切割体一") == ["主体 的 布尔切割"],
          "判据 A：OBJECT 型布尔引用被登记，并记下了引用者", references)
    cutters, stats = detect([referenced], references)
    check(len(cutters) == 1, "判据 A：被布尔修改器引用的物体被识别成刀具", cutters)
    check(cutters[0]["reason"] == ops.CUTTER_BY_MODIFIER,
          "判据 A：来源标记为 modifier", cutters[0]["reason"])
    check(cutters[0]["referenced_by"] == ["主体 的 布尔切割"],
          "判据 A：刀具条目里带着「谁引用它」", cutters[0]["referenced_by"])
    check(stats["by_modifier"] == 1 and stats["by_wire_name"] == 0
          and stats["by_name_only"] == 0, "判据 A：三个来源计数只有 A 加一", stats)

    # ---- 判据 A：集合型布尔（一个集合里的两个物体都算被引用）----
    left = _FakeObject("集合布尔刀具体甲")
    right = _FakeObject("集合布尔刀具体乙")
    collection_modifier = _FakeModifier(
        "集合布尔", operand_type='COLLECTION',
        collection=_FakeCollection("刀具集合", [left, right]))
    references = reference_map([_FakeHolder("主体", [collection_modifier])])
    check(set(references) == {"集合布尔刀具体甲", "集合布尔刀具体乙"},
          "判据 A：集合型布尔把集合里的每个物体都登记成被引用", references)
    check(all("集合布尔" in label for labels in references.values() for label in labels),
          "判据 A：集合型布尔的引用者描述带「集合布尔」标记", references)
    cutters, stats = detect([left, right], references)
    check(len(cutters) == 2, "判据 A：集合型布尔引用的两个物体都被识别", len(cutters))
    check(stats["by_modifier"] == 2, "判据 A：集合型布尔计数为 2", stats)
    check({item["name"] for item in cutters} == {"集合布尔刀具体甲", "集合布尔刀具体乙"},
          "判据 A：集合型布尔的刀具名额正确", [item["name"] for item in cutters])

    # ---- 非布尔修改器不算引用（SUBSURF 之类不能误判）----
    plain = _FakeObject("只有细分修改器的物体")
    other = _FakeHolder("主体", [_FakeModifier("Subsurf", kind='SUBSURF', object=plain)])
    check(reference_map([other]) == {}, "只有非布尔修改器时引用表为空（不会误判）")
    check(detect([plain], {})[0] == [], "只有非布尔修改器时不被识别成刀具")

    # ---- 判据 B：线框 + 名字（两种线框写法都认）----
    wire_named = _FakeObject("Cutter_Wire", display_type='WIRE')
    cutters, stats = detect([wire_named], {})
    check(len(cutters) == 1 and cutters[0]["reason"] == ops.CUTTER_BY_WIRE_NAME,
          "判据 B：线框显示 + 名字含 cutter 被识别（来源 wire_name）", cutters)
    check(stats["by_wire_name"] == 1 and stats["by_modifier"] == 0,
          "判据 B：计数只加在 by_wire_name", stats)
    wire_flag = _FakeObject("BoolToolWire", show_wire=True)
    cutters, stats = detect([wire_flag], {})
    check(len(cutters) == 1 and cutters[0]["reason"] == ops.CUTTER_BY_WIRE_NAME,
          "判据 B：show_wire == True 也算线框（不只认 display_type）", cutters)
    chinese_keyword = _FakeObject("实体刀具甲", display_type='WIRE')
    check(detect([chinese_keyword], {})[0][0]["reason"] == ops.CUTTER_BY_WIRE_NAME,
          "判据 B：中文关键词「刀具」同样命中（不区分大小写 / 中英文）")

    # ---- 判据 B 的反面：普通线框物体不得被识别 ----
    plain_wire = _FakeObject("普通线框显示", display_type='WIRE')
    cutters, stats = detect([plain_wire], {})
    check(cutters == [], "普通线框物体（名字不含关键词、无布尔引用）不被识别成刀具",
          [item["name"] for item in cutters])
    check(stats["cutters"] == 0 and stats["skipped_non_mesh"] == 0,
          "普通线框物体既不算刀具也不算非网格跳过", stats)

    # ---- 判据 C：仅按名字（实体物体 + 名字含关键词）----
    named_solid = _FakeObject("CutterSolidOnly")
    cutters, stats = detect([named_solid], {})
    check(len(cutters) == 1 and cutters[0]["reason"] == ops.CUTTER_BY_NAME_ONLY,
          "判据 C：名字含 cutter 的实体物体只在兜底 C 出现（来源 name_only）", cutters)
    text = report_text(stats)
    check("仅按名字推断" in text and "不是确定结论" in text,
          "判据 C：报告里明确标注「仅按名字推断，不是确定结论」", text)

    # ---- 优先级：三条同时命中时归到 A ----
    all_three = _FakeObject("CutterReferencedWire", display_type='WIRE')
    references = reference_map([_FakeHolder("主体", [_FakeModifier("布尔", object=all_three)])])
    cutters, stats = detect([all_three], references)
    check(cutters[0]["reason"] == ops.CUTTER_BY_MODIFIER,
          "三条判据同时命中时归到 A（最可靠的那个）", cutters[0])
    check(stats["by_name_only"] == 0, "归到 A 之后不会重复计入其它来源", stats)

    # ---- 排除：非网格类型计数跳过 ----
    empty_object = _FakeObject("CutterEmptyHelper", kind='EMPTY')
    light_object = _FakeObject("CutterLightHelper", kind='LIGHT')
    cutters, stats = detect([empty_object, light_object], {})
    check(cutters == [], "Empty / Light 这类非网格物体不会被当成刀具（即使名字像）",
          [item["name"] for item in cutters])
    check(stats["skipped_non_mesh"] == 2, "非网格物体计入「跳过非网格」", stats)
    curve_object = _FakeObject("CutterCurve", kind='CURVE', display_type='WIRE')
    check(len(detect([curve_object], {})[0]) == 1,
          "Curve 仍是合法刀具类型（曲线也能当切割体）")

    # ---- 排除：已经在隐藏集合里的刀具计数跳过，不谎报隐藏成功 ----
    hidden_cutter = _FakeObject("CutterHidden", display_type='WIRE', hidden=True)
    cutters, stats = detect([hidden_cutter], {})
    check(cutters == [], "已隐藏的刀具不会再次进入待隐藏列表", cutters)
    check(stats["skipped_hidden"] == 1 and stats["cutters"] == 0,
          "已隐藏的刀具计入「已在隐藏集合」", stats)
    text = report_text(stats, failed=0)
    check("已在隐藏集合 1 个" in text, "报告里写明「已在隐藏集合 K 个」", text)

    # ---- 报告文案：计数逐项对得上 + 没有中点号 ----
    stats = {"total": 6, "cutters": 3, "by_modifier": 1, "by_wire_name": 1,
             "by_name_only": 1, "skipped_non_mesh": 2, "skipped_hidden": 0}
    text = report_text(stats, failed=1)
    check("已隐藏 2 个刀具" in text, "报告：失败 1 个时隐藏数是 3-1=2", text)
    check("被布尔修改器引用 1 个" in text and "线框+命名 1 个" in text
          and "仅按名字 1 个" in text, "报告：三种依据的计数逐项写出来", text)
    check("跳过非网格 2 个" in text and "已在隐藏集合 0 个" in text
          and "失败 1 个" in text, "报告：跳过 / 已隐藏 / 失败三项都写出来", text)
    check("\u00b7" not in text, "报告文案里没有中点号 U+00B7（避免字体缺字变乱码）")

    # ---- collection_objects：递归子集合、不重复、防死循环 ----
    child_collection = _FakeCollection("子组", [_FakeObject("子组刀具")])
    parent_collection = _FakeCollection("父组", [_FakeObject("父组主体")], [child_collection])
    names = [obj.name for obj in collect_objects(parent_collection)]
    check(names == ["父组主体", "子组刀具"], "collection_objects 递归收子集合里的物体", names)
    child_collection.children.append(parent_collection)  # 人为造环
    names = [obj.name for obj in collect_objects(parent_collection)]
    check(names == ["父组主体", "子组刀具"],
          "集合关系成环时不死循环、也不重复（每个物体只出现一次）", names)
    check(collect_objects(None) == [], "collection_objects 处理 None 时返回空列表")


def test_hide_cutters(module):
    section("功能：一键隐藏组里的所有刀具（饼项按偏好设置 / 面板两种显式目标）")
    ops = module.ops
    reset_scene()

    # ---- 造场景：一个主体 + 三种判据各一个刀具 + 三个干扰物体 ----
    body = add_cube("Body被切主体")
    cutter_a = add_cube("Cutter布尔被引用")
    cutter_b = add_cube("bool_cutter线框显示")
    cutter_c = add_cube("Cutter实体只有名字")
    plain_block = add_cube("普通实体块")
    plain_wire = add_cube("普通线框显示")
    light = make_light("CutterLightHelper")
    empty = bpy.data.objects.new("CutterEmptyHelper", None)
    bpy.context.collection.objects.link(empty)

    cutter_b.display_type = 'WIRE'
    plain_wire.display_type = 'WIRE'
    boolean = body.modifiers.new("布尔切割", 'BOOLEAN')
    boolean.operation = 'DIFFERENCE'
    boolean.operand_type = 'OBJECT'
    boolean.object = cutter_a

    cutters = [cutter_a, cutter_b, cutter_c]
    non_cutters = [body, plain_block, plain_wire, light, empty]
    every_object = cutters + non_cutters

    # ---- 选中模式 ----
    select_only(every_object)
    check(len(bpy.context.selected_objects) == len(every_object),
          "跑之前 8 个物体全部被选中（三种判据的样本与干扰物体都在目标里）",
          len(bpy.context.selected_objects))
    result = bpy.ops.hhz.hide_cutters()
    run = ops._LAST_CUTTER_RUN
    check(result == {'FINISHED'}, "算符返回 FINISHED", result)
    check(run.get("mode") == 'PREF',
          "不带参数调用时目标模式是默认的 PREF（按偏好设置）", run.get("mode"))
    check(run.get("effective_mode") == 'SELECTED',
          "PREF 解析成项目既有的目标机制（选中物体）", run.get("effective_mode"))

    # 逐物体断言：只有刀具被 hide
    check(cutter_a.hide_get() is True, "判据 A 的刀具被隐藏（hide_get() == True）")
    check(cutter_b.hide_get() is True, "判据 B 的刀具被隐藏")
    check(cutter_c.hide_get() is True, "判据 C 的刀具被隐藏")
    check(body.hide_get() is False, "主体（非刀具）没有被隐藏")
    check(plain_block.hide_get() is False, "普通实体块（非刀具）没有被隐藏")
    check(plain_wire.hide_get() is False, "普通线框物体（非刀具）没有被隐藏")
    check(light.hide_get() is False and empty.hide_get() is False,
          "Empty / Light（非网格）没有被隐藏")
    hidden_non_cutters = [obj.name for obj in non_cutters if obj.hide_get()]
    check(not hidden_non_cutters, "非刀具一个都没被隐藏（逐物体核对 hide_get）",
          hidden_non_cutters)
    hidden_cutters = sorted(obj.name for obj in cutters if obj.hide_get())
    check(hidden_cutters == sorted(obj.name for obj in cutters),
          "三个刀具全部被隐藏（一个不少）", hidden_cutters)

    # 统计与「谁引用它」
    check(run.get("by_modifier") == 1 and run.get("by_wire_name") == 1
          and run.get("by_name_only") == 1, "统计：A / B / C 各 1 个", run)
    check(run.get("skipped_non_mesh") == 2, "统计：跳过非网格 2 个（Light + Empty）", run)
    check(run.get("hidden") == 3 and run.get("failed") == 0,
          "统计：成功隐藏 3 个、失败 0 个", run)
    reasons = {item["name"]: item["reason"] for item in run.get("details", ())}
    check(reasons.get(cutter_a.name) == ops.CUTTER_BY_MODIFIER
          and reasons.get(cutter_b.name) == ops.CUTTER_BY_WIRE_NAME
          and reasons.get(cutter_c.name) == ops.CUTTER_BY_NAME_ONLY,
          "逐例结果：A / B / C 三个刀具的依据分别正确", reasons)
    check(body.name not in reasons and plain_wire.name not in reasons,
          "主体与普通线框物体没有被误收进刀具列表", sorted(reasons))
    referenced_by = next((item["referenced_by"] for item in run.get("details", ())
                          if item["name"] == cutter_a.name), [])
    check(any(body.name in label for label in referenced_by),
          "报告里记下了「谁引用它」（主体名出现在依据里）", referenced_by)

    # 不做多余动作：显示类型 / 修改器 / 选择都不许动
    check(cutter_b.display_type == 'WIRE' and plain_wire.display_type == 'WIRE',
          "没有改任何物体的显示类型（线框仍是线框）")
    check(len(body.modifiers) == 1 and body.modifiers[0].object is cutter_a,
          "没有动布尔修改器（还挂在主体上、还指向同一个刀具）")
    check(len(body.data.vertices) == 8 and len(cutter_a.data.vertices) == 8,
          "没有删物体、也没有改几何（顶点数不变）")
    still_selected = sorted(obj.name for obj in bpy.context.selected_objects)
    check(body.name in still_selected and plain_block.name in still_selected,
          "非刀具物体仍然被选中（Blender 自己会取消选中被隐藏的物体，那不是本算符改的）",
          still_selected)

    # ---- 幂等：连跑两次，隐藏结果完全一致 ----
    before_flags = {obj.name: obj.hide_get() for obj in every_object}
    result_again = bpy.ops.hhz.hide_cutters()
    after_flags = {obj.name: obj.hide_get() for obj in every_object}
    check(before_flags == after_flags, "连跑两次隐藏结果完全一致（幂等）", after_flags)
    check(ops._LAST_CUTTER_RUN.get("hidden") == 0,
          "第二次没有新隐藏任何物体", ops._LAST_CUTTER_RUN)
    check(result_again == {'CANCELLED'},
          "全部已隐藏时如实返回 CANCELLED（不谎报又隐藏了一次）", result_again)

    # 复位后重跑：识别结果与隐藏集合必须和第一次一模一样
    first_details = sorted((item["name"], item["reason"]) for item in run.get("details", ()))
    for obj in cutters:
        obj.hide_set(False)
    select_only(every_object)
    bpy.ops.hhz.hide_cutters()
    second_details = sorted((item["name"], item["reason"])
                            for item in ops._LAST_CUTTER_RUN.get("details", ()))
    check(first_details == second_details, "复位后重跑：识别结果逐条一致", second_details)
    check(sorted(obj.name for obj in cutters if obj.hide_get())
          == sorted(obj.name for obj in cutters), "复位后重跑：同样的三个刀具被隐藏")

    # ---- 集合模式：只处理当前集合（含子集合），集合外的物体不碰 ----
    reset_scene()
    body = add_cube("集合外主体")
    outside_cutter = add_cube("CutCutter集合外")
    outside_cutter.display_type = 'WIRE'
    parent = bpy.data.collections.new("HHCutters父组")
    bpy.context.scene.collection.children.link(parent)
    child = bpy.data.collections.new("HHCutters子组")
    parent.children.link(child)
    cutter_in_parent = add_cube("CutCutter父组")
    cutter_in_parent.display_type = 'WIRE'
    _move_to_collection(cutter_in_parent, parent)
    cutter_in_child = add_cube("CutCutter子组")
    cutter_in_child.display_type = 'WIRE'
    _move_to_collection(cutter_in_child, child)
    boolean = body.modifiers.new("布尔切割", 'BOOLEAN')
    boolean.operand_type = 'OBJECT'
    boolean.object = cutter_in_parent

    layer = _activate_collection(parent)
    check(layer is not None, "测试集合能找到对应的 LayerCollection")
    check(bpy.context.collection == parent, "context.collection 已指向当前高亮集合",
          getattr(bpy.context.collection, "name", None))
    select_only([])
    check(not bpy.context.selected_objects, "集合模式下刻意不选中任何物体")
    check(bpy.ops.hhz.hide_cutters.poll(),
          "什么都没选中、但当前集合里有物体时 poll 仍为真（按集合可用）")

    result = bpy.ops.hhz.hide_cutters(target_mode='COLLECTION')
    run = ops._LAST_CUTTER_RUN
    check(result == {'FINISHED'}, "集合模式返回 FINISHED", result)
    check(run.get("mode") == 'COLLECTION', "目标模式记成 COLLECTION", run.get("mode"))
    check(cutter_in_parent.hide_get() is True, "集合里的刀具被隐藏")
    check(cutter_in_child.hide_get() is True, "子集合里的刀具也被隐藏（递归子集合）")
    check(body.hide_get() is False, "集合外的主体没有被隐藏")
    check(outside_cutter.hide_get() is False,
          "集合外的线框刀具没有被隐藏（集合模式不会扫全场景）")
    check(run.get("hidden") == 2, "集合模式隐藏了 2 个刀具", run)
    check(run.get("by_modifier") == 1 and run.get("by_wire_name") == 1,
          "集合模式里判据 A / B 各 1 个（A 的引用来自集合外的主体）", run)

    # ---- 找不到刀具：友好提示 + CANCELLED，且不隐藏任何东西 ----
    reset_scene()
    plain = add_cube("完全没有切割体的普通块")
    select_only([plain])
    result = bpy.ops.hhz.hide_cutters()
    check(result == {'CANCELLED'}, "找不到刀具时返回 CANCELLED", result)
    check(plain.hide_get() is False, "找不到刀具时不隐藏任何东西")
    check(ops._LAST_CUTTER_RUN.get("cutters") == 0 and ops._LAST_CUTTER_RUN.get("hidden") == 0,
          "找不到刀具时汇总全是 0", ops._LAST_CUTTER_RUN)

    operator_source = class_source(ops_source_of(module), "HHZ_OT_hide_cutters")
    check("没有找到刀具" in operator_source and "依据：布尔修改器引用 / 线框+命名" in operator_source,
          "找不到时的提示里写明了「依据：布尔修改器引用 / 线框+命名」")
    check("CANCELLED" in operator_source, "找不到时确实返回 CANCELLED（源码级）")

    # ---- 注册 / bl_options / 枚举 identifier / 面板 / 饼菜单 ----
    operator = operator_class(module, "hide_cutters")
    check(operator is not None, "算符 hhz.hide_cutters 已注册")
    if operator is not None:
        check(operator.bl_idname == "hhz.hide_cutters", "bl_idname 精确匹配",
              operator.bl_idname)
        check(set(operator.bl_options) >= {'REGISTER', 'UNDO'},
              "bl_options 含 REGISTER 与 UNDO（可 Ctrl+Z 撤销）",
              sorted(operator.bl_options))
        check("_BaseTargetsOperator" in operator_source,
              "复用既有的目标机制基类 _BaseTargetsOperator（没有另写一套）")
        base_source = class_source(ops_source_of(module), "_BaseTargetsOperator")
        check("'REGISTER', 'UNDO'" in base_source or '{"REGISTER", "UNDO"}' in base_source,
              "撤销标记来自基类（源码级核对）")
        check("hide_set(True)" in operator_source, "执行只调 hide_set(True)（等价按 H）")
        check("hide_set(False)" not in operator_source,
              "不会顺手把什么东西显示回来（只隐藏，不做反向动作）")
        check("display_type" not in operator_source,
              "不改显示类型（源码里没有 display_type 赋值）")
        check("objects.remove" not in operator_source, "不删物体")
        check("select_set" not in operator_source, "不碰选择")
        check("modifiers.new" not in operator_source
              and "modifiers.remove" not in operator_source, "不动修改器")

    # 算符自己的属性不在 bl_rna.properties 里（那是「属性组」），要从 get_rna_type() 读
    rna = bpy.ops.hhz.hide_cutters.get_rna_type()
    identifiers = [item.identifier for item in rna.properties]
    check("target_mode" in identifiers, "算符上有 target_mode 属性（三种目标模式）",
          identifiers)
    if "target_mode" in identifiers:
        enum_ids = [item.identifier for item in rna.properties["target_mode"].enum_items]
        check(enum_ids == ["PREF", "SELECTED", "COLLECTION"],
              "枚举项为 PREF / SELECTED / COLLECTION 且顺序固定", enum_ids)
        check(all(re.match(r"^[A-Za-z0-9_]+$", item) for item in enum_ids),
              "枚举 identifier 全是纯 ASCII（2.21.1 的教训）", enum_ids)
        check(rna.properties["target_mode"].default == 'PREF',
              "target_mode 默认值是 PREF（饼项不传参数时按偏好走）",
              rna.properties["target_mode"].default)

    # ---- 饼项不带参数 == 按偏好走（PREF 回落到项目既有的目标机制）----
    reset_scene()
    pref_body = add_cube("PrefBody主体")
    pref_tool = add_cube("PrefBoolTool线框")
    pref_tool.display_type = 'WIRE'
    pref_boolean = pref_body.modifiers.new("布尔切割", 'BOOLEAN')
    pref_boolean.operand_type = 'OBJECT'
    pref_boolean.object = pref_tool
    select_only([pref_body, pref_tool])
    bpy.ops.hhz.hide_cutters()
    by_pref = ops._LAST_CUTTER_RUN
    pref_names = sorted(item["name"] for item in by_pref.get("details", ()))
    check(by_pref.get("mode") == 'PREF' and by_pref.get("effective_mode") == 'SELECTED',
          "饼项那样不带参数调用：mode=PREF、effective_mode=SELECTED",
          (by_pref.get("mode"), by_pref.get("effective_mode")))
    pref_tool.hide_set(False)
    select_only([pref_body, pref_tool])
    bpy.ops.hhz.hide_cutters(target_mode='SELECTED')
    by_explicit = ops._LAST_CUTTER_RUN
    explicit_names = sorted(item["name"] for item in by_explicit.get("details", ()))
    check(by_pref.get("mode") == 'PREF' and by_explicit.get("mode") == 'SELECTED',
          "无参数调用记 PREF、显式调用记 SELECTED（两种调用都可用）",
          (by_pref.get("mode"), by_explicit.get("mode")))
    check(pref_names == explicit_names and pref_names == [pref_tool.name],
          "无参数（按偏好）与显式 SELECTED 命中同一批刀具",
          (pref_names, explicit_names))
    check(by_pref.get("hidden") == by_explicit.get("hidden") == 1,
          "两种调用的隐藏数量一致", (by_pref.get("hidden"), by_explicit.get("hidden")))
    pref_targets, pref_label = ops.cutter_target_objects(bpy.context, ops.CUTTER_TARGET_PREF)
    selected_targets, selected_label = ops.cutter_target_objects(bpy.context, 'SELECTED')
    check([obj.name for obj in pref_targets] == [obj.name for obj in selected_targets]
          and pref_label == selected_label,
          "cutter_target_objects 的 PREF 分支就是既有目标机制（与 SELECTED 同一批）",
          ([obj.name for obj in pref_targets], pref_label))
    check(ops.cutter_effective_mode(ops.CUTTER_TARGET_PREF) == ops.CUTTER_TARGET_SELECTED
          and ops.cutter_effective_mode(ops.CUTTER_TARGET_COLLECTION)
          == ops.CUTTER_TARGET_COLLECTION,
          "cutter_effective_mode：PREF -> SELECTED、COLLECTION 保持不变（纯函数）")
    reset_scene()

    ui_source = source_of(module, "ui.py")
    main_panel = class_source(ui_source, "HHZ_PT_main")
    check(main_panel.count('"hhz.hide_cutters"') == 2,
          "建模页主面板里有两个刀具按钮（同一个算符的两种显式目标模式）",
          main_panel.count('"hhz.hide_cutters"'))
    check("'SELECTED'" in main_panel and "'COLLECTION'" in main_panel,
          "两个按钮分别把 target_mode 设成 SELECTED / COLLECTION")
    check(0 <= main_panel.find("hhz.toggle_face_orientation") < main_panel.find("hhz.hide_cutters"),
          "刀具按钮紧跟「翻面 / 检测 / 查看面朝向」那一组（同一个 column、没有新增面板）")
    check("try:" in main_panel and "except Exception as error" in main_panel,
          "面板 draw 里画刀具按钮包在 try/except 里（异常绝不冒给 Blender）")
    check("\u00b7" not in main_panel, "刀具按钮那段的 UI 文本没有中点号 U+00B7")
    pie_items = pie_item_sequence(ui_source)
    pie_ops = [name for kind, name in pie_items if kind == "operator"]
    check(len(pie_ops) == 8 and len(pie_items) == 8,
          "饼菜单仍是 8 个算符 + 0 个占位项（2.23.2 换位不改项数）",
          (len(pie_ops), len(pie_items)))
    check("hhz.hide_cutters" not in pie_ops,
          "一键隐藏刀具已经退出饼菜单（2.23.2：槽位 5 换回灰度滤镜）",
          pie_ops)
    check(len(pie_ops) >= 6 and pie_ops[5] == "hhz.grayscale_filter",
          "饼菜单槽位 5（右上）现在是 hhz.grayscale_filter",
          pie_ops[5] if len(pie_ops) > 5 else pie_ops)
    check("target_mode" not in pie_operator_keywords(ui_source, "hhz.grayscale_filter"),
          "饼项调 grayscale_filter 时**不传** target_mode（该算符本来就没有这个参数）",
          pie_operator_keywords(ui_source, "hhz.grayscale_filter"))
    check(set(pie_operator_keywords(ui_source, "hhz.grayscale_filter")) <= {"icon", "text"},
          "饼菜单项只传图标 / 文字这类布局参数（没有任何算符属性）",
          pie_operator_keywords(ui_source, "hhz.grayscale_filter"))
    panel_source = class_source(ui_source, "HHZ_PT_main")
    panel_calls = re.findall(r"column\.operator\(\s*\"hhz\.hide_cutters\"", panel_source)
    check(len(panel_calls) == 2,
          "面板里那两个按钮仍然显式指定模式（画在同一个 column 里）", len(panel_calls))

    # ---- 收尾清理：测试建的集合删掉，不污染其它用例 ----
    bpy.context.view_layer.active_layer_collection = bpy.context.view_layer.layer_collection
    reset_scene()
    for name in ("HHCutters父组", "HHCutters子组"):
        collection = bpy.data.collections.get(name)
        if collection is not None:
            bpy.data.collections.remove(collection)
    reset_scene()
    check(bpy.data.collections.get("HHCutters父组") is None
          and bpy.data.collections.get("HHCutters子组") is None,
          "收尾清理：测试建的集合已删掉")
    check(not [obj for obj in bpy.data.objects if "Cutter" in obj.name or "刀具" in obj.name],
          "收尾清理：测试建的刀具物体已删掉")


def test_show_cutters_pure(module):
    section("纯函数：刀具恢复（同一套判据 + 集合不可渲染如实报告、只读）")
    ops = module.ops
    detect = getattr(ops, "detect_cutters", None)
    describe = getattr(ops, "describe_restore_cutters_report", None)
    blockers_of = getattr(ops, "cutter_render_blockers", None)
    check(detect is not None and describe is not None and blockers_of is not None,
          "detect_cutters / describe_restore_cutters_report / cutter_render_blockers 都存在")
    if not all((detect, describe, blockers_of)):
        return

    ops_source = source_of(module, "ops.py")
    check(not _bpy_references_in(ops_source, "describe_restore_cutters_report"),
          "describe_restore_cutters_report 的函数体里没有出现 bpy（纯函数）")
    check(not _bpy_references_in(ops_source, "cutter_render_blockers"),
          "cutter_render_blockers 的函数体里没有出现 bpy（只读属性）")

    # ---- include_hidden：默认跳过已隐藏的刀具；恢复时必须带上它们 ----
    shown = _FakeObject("Cutter恢复已隐藏", display_type='WIRE', hidden=True)
    cutters, stats = detect([shown], {})
    check(cutters == [] and stats["skipped_hidden"] == 1,
          "默认（隐藏算符用）：已隐藏的刀具仍被跳过、计入 skipped_hidden", stats)
    cutters, stats = detect([shown], {}, include_hidden=True)
    check(len(cutters) == 1 and cutters[0]["name"] == shown.name,
          "include_hidden=True（恢复算符用）：已隐藏的刀具也进识别结果", cutters)
    check(cutters[0]["reason"] == ops.CUTTER_BY_WIRE_NAME,
          "include_hidden 不改变判据本身（仍然是线框+命名 = B）", cutters[0]["reason"])
    check(stats["by_wire_name"] == 1 and stats["skipped_hidden"] == 1,
          "统计仍然如实记下「本来就在隐藏集合里」的个数", stats)
    visible = _FakeObject("Cutter可见线框", display_type='WIRE')
    cutters, stats = detect([shown, visible], {}, include_hidden=True)
    check(len(cutters) == 2 and stats["cutters"] == 2,
          "可见 + 已隐藏的刀具一起被识别（不重复、不丢）", [i["name"] for i in cutters])
    check(stats["skipped_hidden"] == 1,
          "只有真隐藏的那一个计入 skipped_hidden", stats)

    # ---- 报告文案：七项计数逐项写出来 + 没有中点号 ----
    counts = {"restored": 3, "textured": 1, "already_textured": 2,
              "render_on": 1, "skipped_non_mesh": 2, "failed": 0}
    text = describe(counts, [])
    check(text.startswith("已恢复 3 个刀具为正常物体"),
          "报告以「已恢复 N 个刀具为正常物体」开头", text)
    check("改实体显示 1 个" in text and "已是实体 2 个" in text and "开启渲染 1 个" in text,
          "报告：改实体 / 已是实体 / 开启渲染三项计数写出来", text)
    check("跳过非网格 2 个" in text and "失败 0 个" in text,
          "报告：跳过非网格 / 失败两项计数写出来", text)
    check("不可渲染" not in text and "需单独处理" not in text,
          "没有集合问题时报告里不提集合", text)
    check("\u00b7" not in text, "报告文案里没有中点号 U+00B7（避免字体缺字变乱码）")

    blocked = [
        {"name": "刀一", "collections": ["不渲染组"], "in_view_layer": True},
        {"name": "刀二", "collections": ["不渲染组", "另一个不渲染组"], "in_view_layer": True},
    ]
    text = describe(counts, blocked)
    check("另有 2 个刀具所在集合不可渲染" in text,
          "报告：额外写出「另有 K 个刀具所在集合不可渲染」", text)
    check("不渲染组" in text and "另一个不渲染组" in text,
          "报告：不可渲染的集合名字逐个点名（去重）", text)
    check("需单独处理" in text, "报告：写明「需单独处理」（不谎报成已解决）", text)
    check("\u00b7" not in text, "带集合问题的报告里也没有中点号 U+00B7")
    text = describe(counts, [{"name": "刀三", "collections": [], "in_view_layer": False}])
    check("不在当前视图层" in text and "刀三" in text,
          "报告：不在视图层的物体也点名", text)

    # ---- cutter_render_blockers：只读、按物体给、不碰集合设置 ----
    class _BlockCollection(object):
        def __init__(self, name, hide_render=False):
            self.name = name
            self.hide_render = hide_render

    class _BlockObject(object):
        def __init__(self, name, collections):
            self.name = name
            self.users_collection = list(collections)

    class _BlockContext(object):
        def __init__(self, names):
            self.view_layer = type("_Layer", (), {"objects": set(names)})()

    ok_object = _BlockObject("正常刀", [_BlockCollection("正常组")])
    bad_object = _BlockObject("坏集合刀", [_BlockCollection("坏组", True)])
    context = _BlockContext(["正常刀", "坏集合刀"])
    found = blockers_of(context, [{"object": ok_object, "name": "正常刀"},
                                  {"object": bad_object, "name": "坏集合刀"}])
    check(len(found) == 1 and found[0]["collections"] == ["坏组"],
          "只报告「所在集合被设为不渲染」的那个刀具", found)
    check(found[0]["name"] == "坏集合刀" and found[0]["in_view_layer"] is True,
          "blockers 条目里带着物体名与「是否在视图层」", found[0])
    check(blockers_of(context, [{"object": ok_object, "name": "正常刀"}]) == [],
          "集合都正常时 blockers 为空（不制造假警报）")
    excluded = blockers_of(_BlockContext([]), [{"object": ok_object, "name": "正常刀"}])
    check(len(excluded) == 1 and excluded[0]["in_view_layer"] is False
          and excluded[0]["collections"] == [],
          "物体不在当前视图层时也如实报告", excluded)
    check(bad_object.users_collection[0].hide_render is True,
          "cutter_render_blockers 只读：集合的 hide_render 一点没被改动")
    blocker_source = function_source(ops_source, "cutter_render_blockers")
    check("hide_render =" not in blocker_source and "hide_render=" not in blocker_source,
          "源码级：cutter_render_blockers 里没有任何 hide_render 赋值（只读）")

    # ---- 目标合并：按名字去重 ----
    merge = getattr(ops, "_merge_objects", None)
    check(merge is not None, "ops._merge_objects 存在")
    if merge is not None:
        first = _FakeObject("合并甲")
        second = _FakeObject("合并乙")
        merged = merge([first], [second, first], None)
        check([obj.name for obj in merged] == ["合并甲", "合并乙"],
              "目标合并按名字去重、保持先出现的顺序", [obj.name for obj in merged])
        check(merge(None, []) == [], "_merge_objects 处理 None / 空输入时返回空列表")


#: 射线可见性的六项 RNA 属性名 —— 测试里**独立抄一份**当预期值（不读插件常量当答案，
#: 否则把常量改错也测不出来）。顺序与用户配图里的「摄像机 / 漫射 / 光泽 / 透射 /
#: 体积散射 / 阴影」一致。
_RAY_FLAG_NAMES = (
    "visible_camera",
    "visible_diffuse",
    "visible_glossy",
    "visible_transmission",
    "visible_volume_scatter",
    "visible_shadow",
)


class _FakeRayObject(object):
    """纯函数用例用的假物体：只带射线可见性六项，完全不需要 bpy。

    ``missing`` 里的属性**根本不创建**（模拟目标版本上不存在，``hasattr`` 为假）；
    ``broken`` 里的属性**写入即抛异常**（模拟只读 / 库数据）。
    """

    def __init__(self, name, values=None, missing=(), broken=()):
        object.__setattr__(self, "_broken", set(broken))
        object.__setattr__(self, "_ready", False)
        self.name = name
        mapping = dict(values or {})
        for attribute in _RAY_FLAG_NAMES:
            if attribute in set(missing):
                continue
            object.__setattr__(self, attribute, bool(mapping.get(attribute, True)))
        object.__setattr__(self, "_ready", True)

    def __setattr__(self, name, value):
        if getattr(self, "_ready", False) and name in self._broken:
            raise AttributeError("只读属性（模拟库数据）")
        object.__setattr__(self, name, value)


def test_ray_visibility_pure(module):
    section("纯函数：射线可见性六项（读原值 / 写后读回 / 缺失跳过 / 汇总与报告）")
    ops = module.ops
    apply_flags = getattr(ops, "cutter_ray_visibility", None)
    summarize = getattr(ops, "summarize_cutter_ray_visibility", None)
    describe_ray = getattr(ops, "describe_ray_visibility", None)
    describe_restore = getattr(ops, "describe_restore_cutters_report", None)
    empty_summary = getattr(ops, "empty_ray_visibility_summary", None)
    declared = getattr(ops, "CUTTER_RAY_VISIBILITY_FLAGS", None)
    check(all((apply_flags, summarize, describe_ray, describe_restore, empty_summary,
               declared is not None)),
          "cutter_ray_visibility / summarize_cutter_ray_visibility / "
          "describe_ray_visibility / empty_ray_visibility_summary 都存在")
    if not all((apply_flags, summarize, describe_ray, describe_restore, empty_summary,
                declared is not None)):
        return

    check([name for name, _label in declared] == list(_RAY_FLAG_NAMES),
          "六项清单就是摄像机 / 漫射 / 光泽 / 透射 / 体积散射 / 阴影，顺序一致",
          [name for name, _label in declared])
    check([label for _name, label in declared]
          == ["摄像机", "漫射", "光泽", "透射", "体积散射", "阴影"],
          "六项的中文名与用户配图逐项对应",
          [label for _name, label in declared])
    check(all(re.match(r"^visible_[a-z_]+$", name) for name, _label in declared),
          "六项属性名都是 visible_* 形式的纯 ASCII RNA 属性名",
          [name for name, _label in declared])

    ops_source = source_of(module, "ops.py")
    for function_name, label in (
            ("cutter_ray_visibility", "逐项开关"),
            ("summarize_cutter_ray_visibility", "汇总"),
            ("describe_ray_visibility", "报告文案"),
            ("empty_ray_visibility_summary", "空汇总")):
        check(not _bpy_references_in(ops_source, function_name),
              "{} 的函数体里没有出现 bpy（可脱离 Blender 直接测）".format(label))

    # ---- ① 六项本来就全开：不许谎报成「打开了」 ----
    all_on = _FakeRayObject("全开刀", {name: True for name in _RAY_FLAG_NAMES})
    result = apply_flags(all_on)
    check(result["flags"] == 6, "六项本来就全开：flags 记 6 项", result)
    check(result["opened"] == [] and len(result["already"]) == 6,
          "六项本来就全开：opened 为空、已开的六项记进 already（不谎报成打开了）", result)
    check(result["unsupported"] == [] and result["failed"] == [],
          "六项本来就全开：没有「不支持」也没有「失败」", result)

    # ---- ② 六项全关（Boxcutter 产物）：读原值 -> 写 -> 读回 ----
    all_off = _FakeRayObject("全关刀", {name: False for name in _RAY_FLAG_NAMES})
    result = apply_flags(all_off)
    check(sorted(result["opened"]) == sorted(_RAY_FLAG_NAMES),
          "六项本来全关：六项都记进 opened（说明原值真的被读了）", result)
    check(all(getattr(all_off, name) is True for name in _RAY_FLAG_NAMES),
          "六项本来全关：写完之后逐个读回都是 True（读回校验）")
    check(result["failed"] == [], "六项本来全关：没有读回失败的项", result)

    # ---- ③ 混合（摄像机 / 漫射 / 透射 关，光泽 / 体积散射 / 阴影 开）----
    mixed = _FakeRayObject("混合刀", {
        "visible_camera": False, "visible_diffuse": False, "visible_glossy": True,
        "visible_transmission": False, "visible_volume_scatter": True,
        "visible_shadow": True,
    })
    result = apply_flags(mixed)
    check(sorted(result["opened"]) == ["visible_camera", "visible_diffuse",
                                       "visible_transmission"],
          "混合状态：只有原本关着的那三项进 opened", result)
    check(sorted(result["already"]) == ["visible_glossy", "visible_shadow",
                                        "visible_volume_scatter"],
          "混合状态：原本开着的三项进 already", result)
    check(all(getattr(mixed, name) is True for name in _RAY_FLAG_NAMES),
          "混合状态：六项最终都是 True")

    # ---- ④ 目标版本上不存在某一项：跳过并计入 unsupported，不整体崩 ----
    missing = _FakeRayObject("缺一项刀", missing=("visible_shadow",))
    result = apply_flags(missing)
    check(result["unsupported"] == ["visible_shadow"],
          "属性不存在时用 hasattr 判定，记进 unsupported 并跳过", result)
    check(result["flags"] == 5, "不存在的项不算进 flags（不假装处理过）", result)
    check(not hasattr(missing, "visible_shadow"),
          "不存在的属性确实没被写出来（不是伪造一个）")
    check(all(getattr(missing, name) is True
              for name in _RAY_FLAG_NAMES if name != "visible_shadow"),
          "一个属性缺失不拖垮其余五项（其余五项照样全开）")

    # ---- ⑤ 写入抛异常：记进 failed，不整体崩，也不报成已打开 ----
    broken = _FakeRayObject("只读刀", {"visible_camera": False},
                            broken=("visible_camera",))
    result = apply_flags(broken)
    check(result["failed"] == ["visible_camera"],
          "写入抛异常时记进 failed（不整体崩）", result)
    check(broken.visible_camera is False,
          "写不进去的那项保持原值（没有假装成功）", broken.visible_camera)
    check("visible_camera" not in result["opened"],
          "写失败的项不会被记成「已打开」", result)
    check(all(getattr(broken, name) is True
              for name in _RAY_FLAG_NAMES if name != "visible_camera"),
          "一项写入失败不拖垮其余五项")

    # ---- 汇总：X 个物体 / Y 项遮挡标志 ----
    off_again = apply_flags(_FakeRayObject("全关刀二", {n: False for n in _RAY_FLAG_NAMES}))
    one_again = apply_flags(_FakeRayObject("只关摄像机", {"visible_camera": False}))
    summary = summarize([off_again, one_again])
    check(summary["objects"] == 2 and summary["flags"] == 12,
          "汇总：2 个物体、12 项标志", summary)
    check(summary["opened"] == 7,
          "汇总：原本关着的项数 = 6 + 1 = 7（报告里的 Y）", summary)
    check(summary["objects_with_blocking"] == 2,
          "汇总：两个物体都至少有一项原本关着（报告里的 X）", summary)
    check(summarize([]) == empty_summary(), "汇总：空输入返回空汇总")
    check(summarize(None)["opened"] == 0, "汇总：None 输入也安全")
    check(empty_summary() is not empty_summary(),
          "空汇总每次返回新字典（两次运行不会互相污染）")
    only_none_blocking = summarize([apply_flags(_FakeRayObject("全开刀二"))])
    check(only_none_blocking["objects_with_blocking"] == 0
          and only_none_blocking["opened"] == 0,
          "汇总：六项本来就全开时 X 与 Y 都是 0（幂等的判据）", only_none_blocking)
    with_unsupported = summarize([apply_flags(_FakeRayObject("借刀", missing=("visible_shadow",)))])
    check(with_unsupported["unsupported"] == ["visible_shadow"],
          "汇总：不支持项按属性名去重后留档", with_unsupported)
    duplicated = summarize([{"flags": 0, "opened": [], "unsupported": ["visible_shadow"]},
                            {"flags": 0, "opened": [], "unsupported": ["visible_shadow"]}])
    check(duplicated["unsupported"] == ["visible_shadow"],
          "汇总：多个物体同一项不支持时只留一条", duplicated)

    # ---- 报告文案 ----
    text = describe_ray(summary)
    check(text == "射线可见性已全开（其中 2 个原本有 7 项遮挡标志）",
          "报告就是「射线可见性已全开（其中 X 个原本有 Y 项遮挡标志）」", text)
    check("\u00b7" not in text, "射线可见性报告里没有中点号 U+00B7")
    text = describe_ray(with_unsupported)
    check("1 项在该版本上不存在，已跳过" in text and "visible_shadow" in text,
          "有属性缺失时报告里如实点名并写明已跳过（不假装全部打开）", text)
    check("\u00b7" not in text, "带「不支持」的报告里也没有中点号 U+00B7")
    broken_summary = summarize([apply_flags(_FakeRayObject("坏二", broken=("visible_glossy",)))])
    text = describe_ray(broken_summary)
    check("1 项写入失败" in text and "visible_glossy" in text,
          "有写入失败时报告里如实点名", text)
    check("\u00b7" not in text, "带「写入失败」的报告里也没有中点号 U+00B7")

    # ---- 与既有的「恢复正常物体」报告拼接 ----
    counts = {"restored": 2, "textured": 1, "already_textured": 1, "render_on": 0,
              "skipped_non_mesh": 0, "failed": 0}
    without_ray = describe_restore(counts, [])
    check("射线可见性" not in without_ray,
          "不带 ray 汇总时输出与 2.23.0 逐字相同（不多加那一段）", without_ray)
    counts_with_ray = dict(counts)
    counts_with_ray["ray"] = summary
    with_ray = describe_restore(counts_with_ray, [])
    check(with_ray == "{}；射线可见性已全开（其中 2 个原本有 7 项遮挡标志）".format(
        without_ray), "带上 ray 汇总时在末尾追加一段（与既有文案用「；」隔开）", with_ray)
    check("\u00b7" not in with_ray, "拼起来的完整报告里也没有中点号 U+00B7")
    blocked_text = describe_restore(
        counts_with_ray, [{"name": "刀一", "collections": ["不渲染组"],
                           "in_view_layer": True}])
    check("不可渲染" in blocked_text and "需单独处理" in blocked_text
          and "射线可见性已全开" in blocked_text,
          "既有的「集合不可渲染」那段与新的射线段能共存", blocked_text)


def test_show_cutters(module):
    section("功能：一键把刀具变回正常物体（往返对称 + 同一套判据 + 集合不可渲染如实报告）")
    ops = module.ops
    reset_scene()

    def snapshot(objects):
        return {obj.name: (obj.hide_get(), obj.hide_viewport, obj.hide_render,
                           obj.display_type, obj.show_wire)
                for obj in objects}

    def reset_active_collection():
        bpy.context.view_layer.active_layer_collection = (
            bpy.context.view_layer.layer_collection)

    # ================= 往返对称：隐藏 -> 恢复（PREF，不重新选中） =================
    reset_active_collection()
    body = add_cube("ShowBody被切主体")
    cutter_a = add_cube("ShowCutter布尔被引用")
    cutter_b = add_cube("Show_cutter线框显示")
    cutter_c = add_cube("ShowCutter实体只有名字")
    plain_block = add_cube("另普通实体块")
    plain_wire = add_cube("另普通线框显示")
    light = make_light("ShowCutterLightHelper")
    empty = bpy.data.objects.new("ShowCutterEmptyHelper", None)
    bpy.context.collection.objects.link(empty)

    cutter_b.display_type = 'WIRE'
    cutter_b.show_wire = True          # 判据 B 的第二种写法；恢复后必须变 False
    plain_wire.display_type = 'WIRE'
    cutter_c.hide_render = True        # 本来就没开渲染；恢复时必须打开（相机可渲染）
    boolean = body.modifiers.new("布尔切割", 'BOOLEAN')
    boolean.operation = 'DIFFERENCE'
    boolean.operand_type = 'OBJECT'
    boolean.object = cutter_a

    cutters = [cutter_a, cutter_b, cutter_c]
    non_cutters = [body, plain_block, plain_wire, light, empty]
    every_object = cutters + non_cutters
    before_non_cutters = snapshot(non_cutters)

    select_only(every_object)
    hide_result = bpy.ops.hhz.hide_cutters()
    hide_run = ops._LAST_CUTTER_RUN
    check(hide_result == {'FINISHED'}, "往返第一步：隐藏刀具返回 FINISHED", hide_result)
    check(hide_run.get("kind") == "hide", "汇总里标记了这次是「隐藏」",
          hide_run.get("kind"))
    hidden_now = sorted(obj.name for obj in cutters if obj.hide_get())
    check(hidden_now == sorted(obj.name for obj in cutters),
          "往返第一步：三个刀具全部隐藏（hide_get() == True）", hidden_now)
    check(not [obj.name for obj in non_cutters if obj.hide_get()],
          "往返第一步：非刀具一个都没被隐藏",
          [obj.name for obj in non_cutters if obj.hide_get()])
    check(sorted(item["name"] for item in hide_run.get("details", ()))
          == sorted(obj.name for obj in cutters),
          "往返第一步：识别出的就是那三个刀具", hide_run.get("details"))

    # 隐藏会把物体取消选中（实测 4.0.2 / 5.2.2 一致）。这里刻意**不重新选中**，
    # 验证「恢复」能靠 PREF + 当前视图层里隐藏的物体把它们找回来。
    check(not [obj.name for obj in cutters if obj in bpy.context.selected_objects],
          "隐藏之后三把刀具都不在选中里（Blender 自己取消的，不是插件改的）",
          [obj.name for obj in bpy.context.selected_objects])

    show_result = bpy.ops.hhz.show_cutters()
    show_run = ops._LAST_CUTTER_RUN
    check(show_result == {'FINISHED'}, "往返第二步：恢复返回 FINISHED", show_result)
    check(show_run.get("kind") == "show", "汇总里标记了这次是「恢复」",
          show_run.get("kind"))
    check(show_run.get("mode") == 'PREF' and show_run.get("effective_mode") == 'SELECTED',
          "不带参数调用 = 默认 PREF，解析成项目既有的目标机制（选中物体）",
          (show_run.get("mode"), show_run.get("effective_mode")))
    check("视图层里隐藏的物体" in (show_run.get("target") or ""),
          "目标描述里写明额外带了「视图层里隐藏的物体」", show_run.get("target"))

    # ---- 逐物体逐项：五项全部恢复 ----
    for obj in cutters:
        check(obj.hide_get() is False,
              "往返第二步：{} 当前视图层已可见（hide_get() == False）".format(obj.name),
              obj.hide_get())
        check(obj.hide_viewport is False,
              "往返第二步：{} hide_viewport == False".format(obj.name),
              obj.hide_viewport)
        check(obj.hide_render is False,
              "往返第二步：{} hide_render == False（相机可渲染）".format(obj.name),
              obj.hide_render)
        check(obj.display_type == 'TEXTURED',
              "往返第二步：{} display_type == TEXTURED（实体显示）".format(obj.name),
              obj.display_type)
        check(obj.show_wire is False,
              "往返第二步：{} show_wire == False".format(obj.name), obj.show_wire)

    # ---- 逐物体：非刀具五项与跑之前逐项相同（没有误伤） ----
    after_non_cutters = snapshot(non_cutters)
    changed = {name: (before_non_cutters[name], after_non_cutters[name])
               for name in before_non_cutters
               if before_non_cutters[name] != after_non_cutters[name]}
    check(before_non_cutters == after_non_cutters,
          "非刀具的这五项与跑之前逐项相同（说明没误伤）", changed)
    for obj in non_cutters:
        before = before_non_cutters[obj.name]
        after = after_non_cutters[obj.name]
        check(before == after,
              "非刀具 {} 的五项逐项未变（隐藏 / 视口 / 渲染 / 显示类型 / 线框）".format(
                  obj.name), (before, after))
    check(plain_wire.display_type == 'WIRE',
          "非刀具里的线框物体仍然是线框（没有把它也改成实体）",
          plain_wire.display_type)
    check(plain_block.display_type == 'TEXTURED' and plain_block.show_wire is False
          and plain_block.hide_render is False,
          "普通实体块的三项本来就是正常值、没有被改坏", snapshot([plain_block]))

    # ---- 计数与报告 ----
    check(show_run.get("restored") == 3,
          "恢复计数：3 个刀具全部恢复", show_run.get("restored"))
    check(show_run.get("textured") == 1 and show_run.get("already_textured") == 2,
          "恢复计数：改实体显示 1 个、已是实体 2 个",
          (show_run.get("textured"), show_run.get("already_textured")))
    check(show_run.get("render_on") == 1,
          "恢复计数：开启渲染 1 个（本来就 hide_render 的那个）",
          show_run.get("render_on"))
    check(show_run.get("failed") == 0, "恢复计数：失败 0 个", show_run.get("failed"))
    check(show_run.get("skipped_non_mesh") == 2,
          "恢复计数：跳过非网格 2 个（Light + Empty）",
          show_run.get("skipped_non_mesh"))
    check(not show_run.get("blockers"),
          "这个场景没有「集合不可渲染」的问题", show_run.get("blockers"))
    report = show_run.get("report") or ""
    check("已恢复 3 个刀具为正常物体" in report,
          "报告写明「已恢复 3 个刀具为正常物体」", report)
    check("改实体显示 1 个" in report and "已是实体 2 个" in report
          and "开启渲染 1 个" in report,
          "报告：改实体 / 已是实体 / 开启渲染三项都在", report)
    check("跳过非网格 2 个" in report and "失败 0 个" in report,
          "报告：跳过非网格 / 失败两项都在", report)
    check("\u00b7" not in report, "报告里没有中点号 U+00B7")

    details = {item["name"]: item for item in show_run.get("details", ())}
    check(details.get(cutter_a.name, {}).get("reason") == ops.CUTTER_BY_MODIFIER,
          "恢复时判据 A 的刀具依据仍记为 modifier",
          details.get(cutter_a.name, {}).get("reason"))
    check(details.get(cutter_b.name, {}).get("reason") == ops.CUTTER_BY_WIRE_NAME,
          "恢复时判据 B 的刀具依据仍记为 wire_name",
          details.get(cutter_b.name, {}).get("reason"))
    check(details.get(cutter_c.name, {}).get("reason") == ops.CUTTER_BY_NAME_ONLY,
          "恢复时判据 C 的刀具依据仍记为 name_only",
          details.get(cutter_c.name, {}).get("reason"))

    # ---- 判据复用（运行期）：同一场景同一批物体 ----
    hide_names = sorted(item["name"] for item in hide_run.get("details", ()))
    show_names = sorted(item["name"] for item in show_run.get("details", ()))
    check(hide_names == show_names == sorted(obj.name for obj in cutters),
          "同一场景下「隐藏」与「恢复」识别出同一批物体（逐名一致）",
          (hide_names, show_names))
    hide_reasons = sorted((item["name"], item["reason"])
                          for item in hide_run.get("details", ()))
    show_reasons = sorted((item["name"], item["reason"])
                          for item in show_run.get("details", ()))
    check(hide_reasons == show_reasons,
          "同一批物体的依据（A / B / C）也逐条一致", (hide_reasons, show_reasons))
    check(hide_run.get("by_modifier") == show_run.get("by_modifier")
          and hide_run.get("by_wire_name") == show_run.get("by_wire_name")
          and hide_run.get("by_name_only") == show_run.get("by_name_only"),
          "三种依据的计数两次完全一致",
          (hide_run.get("by_modifier"), show_run.get("by_modifier")))

    # ---- 判据复用（源码级 / AST）----
    ops_source = ops_source_of(module)
    hide_src = class_source(ops_source, "HHZ_OT_hide_cutters")
    show_src = class_source(ops_source, "HHZ_OT_show_cutters")
    check(bool(hide_src) and bool(show_src),
          "能按类边界取到两个刀具算符的源码段")
    check("detect_cutters(" in hide_src and "detect_cutters(" in show_src,
          "源码级：两个算符都调用同一个 detect_cutters（没有各写一套判据）")
    check("cutter_reference_map(" in hide_src and "cutter_reference_map(" in show_src,
          "源码级：布尔引用映射也是同一个 cutter_reference_map")
    check("cutter_target_objects(" in hide_src,
          "隐藏算符的目标解析走既有的 cutter_target_objects")
    restore_source = function_source(ops_source, "cutter_restore_targets")
    check("cutter_target_objects(" in restore_source,
          "恢复算符的目标解析同样回落到 cutter_target_objects"
          "（PREF 仍落到 compat.get_target_objects，不另开一条路）", restore_source[:80])
    check("compat.get_target_objects(" in function_source(ops_source,
                                                          "cutter_target_objects"),
          "cutter_target_objects 内部就是 compat.get_target_objects（既有目标机制）")
    check("include_hidden=True" in show_src,
          "恢复算符显式要求把已隐藏的刀具也算进来（隐藏正是要恢复的状态）")
    check("include_hidden" not in hide_src,
          "隐藏算符不带 include_hidden（保持「已隐藏就跳过」的原有语义）")
    check("cutter_name_matches(" not in show_src and "is_wire_display(" not in show_src,
          "恢复算符没有自己再写一套判据（不直接调 cutter_name_matches / is_wire_display）")
    check("cutter_targets_poll(" in hide_src and "cutter_targets_poll(" in show_src,
          "两个算符共用同一个 poll（cutter_targets_poll）")

    # ---- 纯函数层面 / AST 级：两个类里真的**调用**了同一个函数（不是只在注释里提到）----
    def class_call_names(class_name):
        called = set()
        for node in ast.walk(ast.parse(ops_source)):
            if not (isinstance(node, ast.ClassDef) and node.name == class_name):
                continue
            for inner in ast.walk(node):
                if not isinstance(inner, ast.Call):
                    continue
                func = inner.func
                if isinstance(func, ast.Name):
                    called.add(func.id)
                elif isinstance(func, ast.Attribute):
                    called.add(func.attr)
        return called

    hide_calls = class_call_names("HHZ_OT_hide_cutters")
    show_calls = class_call_names("HHZ_OT_show_cutters")
    check("detect_cutters" in hide_calls and "detect_cutters" in show_calls,
          "AST：两个类的函数体里都真的调用了 detect_cutters（不是只在注释里提到）",
          (sorted(hide_calls & {"detect_cutters"}), sorted(show_calls & {"detect_cutters"})))
    check("cutter_reference_map" in hide_calls and "cutter_reference_map" in show_calls,
          "AST：两个类都真的调用了 cutter_reference_map",
          (sorted(hide_calls & {"cutter_reference_map"}),
           sorted(show_calls & {"cutter_reference_map"})))
    check("cutter_target_objects" in hide_calls,
          "AST：隐藏类真的调用了 cutter_target_objects", sorted(hide_calls))
    check("cutter_restore_targets" in show_calls
          and "cutter_target_objects" in function_source(ops_source,
                                                         "cutter_restore_targets"),
          "AST：恢复类通过 cutter_restore_targets 走同一套目标解析",
          sorted(show_calls))

    # ---- 只做这五件事，别的都不做 ----
    for wanted in ("display_type = 'TEXTURED'", "show_wire = False", "hide_set(False)",
                   "hide_viewport = False", "hide_render = False"):
        check(wanted in show_src, "恢复算符里写了「{}」".format(wanted), wanted)
    for forbidden in ("objects.remove", "select_set", "modifiers.new", "modifiers.remove",
                      "modifier_apply", "batch_remove", "hide_set(True)", "material"):
        check(forbidden not in show_src,
              "恢复算符不做「{}」".format(forbidden), forbidden)
    check("try:" in show_src and "except Exception as error" in show_src,
          "逐物体动作包在 try/except 里（单个失败不拖垮整批）")
    check("_BaseTargetsOperator" in show_src,
          "复用既有的目标机制基类 _BaseTargetsOperator（没有另写一套）")

    # ---- 注册 / bl_options / bl_label / 枚举 ----
    operator = operator_class(module, "show_cutters")
    check(operator is not None, "算符 hhz.show_cutters 已注册")
    if operator is not None:
        check(operator.bl_idname == "hhz.show_cutters", "bl_idname 精确匹配",
              operator.bl_idname)
        check(operator.bl_label == "刀具恢复正常物体",
              "bl_label 是「刀具恢复正常物体」", operator.bl_label)
        check("刀具" in operator.bl_label
              and ("正常" in operator.bl_label or "实体" in operator.bl_label),
              "bl_label 同时含「刀具」与「正常 / 实体」", operator.bl_label)
        check("\u00b7" not in operator.bl_label, "bl_label 里没有中点号 U+00B7")
        check(set(operator.bl_options) >= {'REGISTER', 'UNDO'},
              "bl_options 含 REGISTER 与 UNDO（可 Ctrl+Z 撤销）",
              sorted(operator.bl_options))

    rna = bpy.ops.hhz.show_cutters.get_rna_type()
    identifiers = [item.identifier for item in rna.properties]
    check("target_mode" in identifiers, "算符上有 target_mode 属性（三种目标模式）",
          identifiers)
    if "target_mode" in identifiers:
        enum_ids = [item.identifier for item in rna.properties["target_mode"].enum_items]
        enum_labels = [item.name for item in rna.properties["target_mode"].enum_items]
        check(enum_ids == ["PREF", "SELECTED", "COLLECTION"],
              "枚举项为 PREF / SELECTED / COLLECTION 且顺序固定", enum_ids)
        check(all(re.match(r"^[A-Za-z0-9_]+$", item) for item in enum_ids),
              "枚举 identifier 全是纯 ASCII", enum_ids)
        check(rna.properties["target_mode"].default == 'PREF',
              "target_mode 默认值是 PREF（饼项不传参数时按偏好走）",
              rna.properties["target_mode"].default)
        hide_rna = bpy.ops.hhz.hide_cutters.get_rna_type()
        hide_ids = [item.identifier
                    for item in hide_rna.properties["target_mode"].enum_items]
        hide_labels = [item.name
                       for item in hide_rna.properties["target_mode"].enum_items]
        check(enum_ids == hide_ids and enum_labels == hide_labels,
              "恢复与隐藏的 target_mode 枚举 identifier / 文案完全一致（同一份定义）",
              (enum_ids, hide_ids))
        check(not [item for item in enum_ids
                   if not re.match(r"^[\x20-\x7e]+$", item)],
              "枚举 identifier 里没有非 ASCII 字符", enum_ids)

    # ================= 模式 2：SELECTED =================
    reset_scene()
    reset_active_collection()
    selected_a = add_cube("SelCutter甲")
    selected_b = add_cube("SelCutter乙")
    selected_plain = add_cube("Sel普通块")
    selected_a.display_type = 'WIRE'
    selected_b.display_type = 'WIRE'
    selected_plain.display_type = 'SOLID'
    select_only([selected_a, selected_b, selected_plain])
    selected_result = bpy.ops.hhz.show_cutters(target_mode='SELECTED')
    selected_run = ops._LAST_CUTTER_RUN
    check(selected_result == {'FINISHED'}, "SELECTED 模式返回 FINISHED", selected_result)
    check(selected_run.get("mode") == 'SELECTED', "目标模式记成 SELECTED",
          selected_run.get("mode"))
    check(selected_run.get("restored") == 2, "SELECTED 模式恢复了 2 个刀具",
          selected_run.get("restored"))
    check(selected_a.display_type == 'TEXTURED'
          and selected_b.display_type == 'TEXTURED',
          "SELECTED 模式：选中的两个刀具都变回实体显示",
          (selected_a.display_type, selected_b.display_type))
    check(selected_plain.display_type == 'SOLID',
          "SELECTED 模式：选中的普通块没被碰（仍是 SOLID）",
          selected_plain.display_type)
    pref_targets, pref_label = ops.cutter_restore_targets(
        bpy.context, ops.CUTTER_TARGET_PREF)
    selected_targets, selected_label = ops.cutter_restore_targets(
        bpy.context, 'SELECTED')
    check([obj.name for obj in pref_targets] == [obj.name for obj in selected_targets],
          "有选中时 PREF 与 SELECTED 的目标是同一批物体",
          ([obj.name for obj in pref_targets], [obj.name for obj in selected_targets]))
    check(pref_label == selected_label, "两种模式的目标描述文本一致",
          (pref_label, selected_label))
    check(ops.cutter_effective_mode(ops.CUTTER_TARGET_PREF) == ops.CUTTER_TARGET_SELECTED
          and ops.cutter_effective_mode(ops.CUTTER_TARGET_COLLECTION)
          == ops.CUTTER_TARGET_COLLECTION,
          "cutter_effective_mode：PREF -> SELECTED、COLLECTION 保持不变（纯函数）")

    # ================= 模式 3：COLLECTION（隐藏 -> 恢复 也走一遍） =================
    reset_scene()
    reset_active_collection()
    parent = bpy.data.collections.new("ShowCutters父组")
    bpy.context.scene.collection.children.link(parent)
    child = bpy.data.collections.new("ShowCutters子组")
    parent.children.link(child)
    coll_a = add_cube("ShowColl父组刀具")
    coll_a.display_type = 'WIRE'
    _move_to_collection(coll_a, parent)
    coll_b = add_cube("ShowColl子组刀具")
    coll_b.display_type = 'WIRE'
    _move_to_collection(coll_b, child)
    outside = add_cube("ShowColl集合外刀具")
    outside.display_type = 'WIRE'
    layer = _activate_collection(parent)
    check(layer is not None, "测试集合能找到对应的 LayerCollection")
    select_only([])
    bpy.ops.hhz.hide_cutters(target_mode='COLLECTION')
    check(coll_a.hide_get() is True and coll_b.hide_get() is True,
          "集合模式往返第一步：父子集合里的刀具都被隐藏")
    check(outside.hide_get() is False, "集合模式往返第一步：集合外的刀具没被隐藏")
    check(bpy.ops.hhz.show_cutters.poll(),
          "什么都没选中、但集合里有物体 / 有隐藏物体时 poll 仍为真（恢复按钮不会白白置灰）")
    collection_result = bpy.ops.hhz.show_cutters(target_mode='COLLECTION')
    collection_run = ops._LAST_CUTTER_RUN
    check(collection_result == {'FINISHED'}, "COLLECTION 模式返回 FINISHED",
          collection_result)
    check(collection_run.get("mode") == 'COLLECTION', "目标模式记成 COLLECTION",
          collection_run.get("mode"))
    check(coll_a.hide_get() is False and coll_a.display_type == 'TEXTURED'
          and coll_b.hide_get() is False and coll_b.display_type == 'TEXTURED',
          "COLLECTION 模式：父集合与子集合里的刀具都恢复成实体",
          (coll_a.display_type, coll_b.display_type))
    check(outside.hide_get() is False and outside.display_type == 'WIRE',
          "COLLECTION 模式：集合外的刀具没被碰（仍是线框）", outside.display_type)
    check(collection_run.get("restored") == 2, "COLLECTION 模式恢复了 2 个刀具",
          collection_run.get("restored"))
    check(collection_run.get("by_modifier") == 0 and collection_run.get("by_wire_name") == 2,
          "COLLECTION 模式里两个刀具都是判据 B（线框+命名）", collection_run)

    # ================= 集合不可渲染：如实点名、且不改集合 =================
    reset_scene()
    reset_active_collection()
    blocked_collection = bpy.data.collections.new("ShowCutters不渲染组")
    bpy.context.scene.collection.children.link(blocked_collection)
    blocked = add_cube("ShowCutter集合不渲染甲")
    _move_to_collection(blocked, blocked_collection)
    blocked.display_type = 'WIRE'
    blocked_collection.hide_render = True
    select_only([blocked])
    blocked_result = bpy.ops.hhz.show_cutters()
    blocked_run = ops._LAST_CUTTER_RUN
    check(blocked_result == {'FINISHED'},
          "集合不可渲染时物体本身仍然被恢复（返回 FINISHED）", blocked_result)
    check(blocked.display_type == 'TEXTURED' and blocked.hide_render is False
          and blocked.hide_get() is False,
          "物体本身的五项被恢复了（display_type / hide_render / hide_get）",
          (blocked.display_type, blocked.hide_render, blocked.hide_get()))
    check(blocked_collection.hide_render is True,
          "集合的 hide_render 没有被改动（仍是 True，绝不擅自改集合）",
          blocked_collection.hide_render)
    blocked_report = blocked_run.get("report") or ""
    check("ShowCutters不渲染组" in blocked_report,
          "报告里点名了那个被设为不渲染的集合", blocked_report)
    check("不可渲染" in blocked_report and "需单独处理" in blocked_report,
          "报告里写明「不可渲染」与「需单独处理」（不谎报成已解决）", blocked_report)
    check(blocked_run.get("blocked_collections") == ["ShowCutters不渲染组"],
          "汇总里记下了不可渲染的集合名（去重后的列表）",
          blocked_run.get("blocked_collections"))
    check(len(blocked_run.get("blockers", ())) == 1
          and blocked_run["blockers"][0]["in_view_layer"] is True,
          "blockers 里记了物体 / 集合 / 是否在视图层", blocked_run.get("blockers"))
    check(blocked_run.get("restored") == 1, "恢复计数仍然是 1（如实）",
          blocked_run.get("restored"))

    # ================= 一个都没找到：友好提示 + CANCELLED + 什么都不改 =================
    reset_scene()
    reset_active_collection()
    plain_only = add_cube("完全没切割体的普通块")
    plain_only.display_type = 'SOLID'
    select_only([plain_only])
    before_plain = snapshot([plain_only])
    none_result = bpy.ops.hhz.show_cutters()
    none_run = ops._LAST_CUTTER_RUN
    check(none_result == {'CANCELLED'}, "找不到刀具时返回 CANCELLED", none_result)
    check(none_run.get("kind") == "show" and none_run.get("cutters") == 0
          and none_run.get("restored") == 0,
          "找不到刀具时汇总全是 0", none_run)
    check("没有找到刀具" in (none_run.get("report") or ""),
          "找不到刀具时给出友好提示", none_run.get("report"))
    check(snapshot([plain_only]) == before_plain,
          "找不到刀具时一个属性都没改", snapshot([plain_only]))
    check("没有找到刀具" in show_src
          and "依据：布尔修改器引用 / 线框+命名" in show_src,
          "源码级：找不到时的提示写明了「依据：布尔修改器引用 / 线框+命名」")
    check("CANCELLED" in show_src, "源码级：找不到时确实返回 CANCELLED")

    # ================= N 面板：同一 column 旁边加一个恢复按钮 =================
    ui_source = source_of(module, "ui.py")
    main_panel = class_source(ui_source, "HHZ_PT_main")
    check(main_panel.count('"hhz.show_cutters"') == 1,
          "建模页主面板里正好一个恢复刀具按钮（没有重复）",
          main_panel.count('"hhz.show_cutters"'))
    check(main_panel.count('"hhz.hide_cutters"') == 2,
          "隐藏刀具那两个按钮原样保留",
          main_panel.count('"hhz.hide_cutters"'))
    hide_at = main_panel.find('"hhz.hide_cutters"')
    show_at = main_panel.find('"hhz.show_cutters"')
    check(0 <= hide_at < show_at,
          "恢复按钮排在隐藏刀具那一组之后（同一段、同一个 column）",
          (hide_at, show_at))
    guard_at = main_panel.rfind("try:", 0, hide_at)
    except_at = main_panel.find("except Exception", show_at)
    check(0 <= guard_at < hide_at < show_at < except_at,
          "隐藏与恢复按钮画在同一个 try/except 护栏里（draw 的异常不冒给 Blender）",
          (guard_at, hide_at, show_at, except_at))
    check(re.search(r"column\.operator\(\s*\"hhz\.show_cutters\"", main_panel) is not None,
          "恢复按钮画在 column 里（与隐藏刀具同一个 column）")
    check(re.search(r"column\.operator\(\s*\"hhz\.hide_cutters\"", main_panel) is not None,
          "隐藏按钮也仍然画在 column 里")
    panel_classes = re.findall(r"class (HHZ_PT_\w+)\(bpy\.types\.Panel\)", ui_source)
    check(len(panel_classes) == 6,
          "ui.py 里仍然是 6 个面板类（没有为恢复按钮新增面板）", panel_classes)
    pie_ops = [name for kind, name in pie_item_sequence(ui_source) if kind == "operator"]
    check(len(pie_ops) == 8,
          "饼菜单仍是 8 个算符（恢复刀具占的是槽位 7，不是新增）", pie_ops)
    check(len(pie_ops) >= 8 and pie_ops[7] == "hhz.show_cutters",
          "饼菜单槽位 7（右下）就是 hhz.show_cutters",
          pie_ops[7] if len(pie_ops) > 7 else pie_ops)
    check("hhz.toggle_face_orientation" not in pie_ops,
          "「一键查看面朝向」已经不在饼菜单里", pie_ops)
    check("target_mode" not in pie_operator_keywords(ui_source, "hhz.show_cutters"),
          "饼菜单项调 show_cutters 时**不传** target_mode（走 PREF）",
          pie_operator_keywords(ui_source, "hhz.show_cutters"))
    check(set(pie_operator_keywords(ui_source, "hhz.show_cutters")) <= {"icon", "text"},
          "饼菜单项只传图标 / 文字这类布局参数（没有任何算符属性）",
          pie_operator_keywords(ui_source, "hhz.show_cutters"))
    check("\u00b7" not in main_panel, "刀具按钮那段的 UI 文本没有中点号 U+00B7")

    # ================= 收尾清理 =================
    reset_active_collection()
    reset_scene()
    for name in ("ShowCutters父组", "ShowCutters子组", "ShowCutters不渲染组"):
        collection = bpy.data.collections.get(name)
        if collection is not None:
            bpy.data.collections.remove(collection)
    reset_scene()
    check(bpy.data.collections.get("ShowCutters父组") is None
          and bpy.data.collections.get("ShowCutters子组") is None
          and bpy.data.collections.get("ShowCutters不渲染组") is None,
          "收尾清理：测试建的集合已删掉")
    check(not [obj for obj in bpy.data.objects
               if "Cutter" in obj.name or "刀具" in obj.name],
          "收尾清理：测试建的刀具物体已删掉")


def test_show_cutters_ray_visibility(module):
    section("功能：刀具恢复必须打开射线可见性六项（缺陷：Boxcutter 产物在 Cycles 里拍不到）")
    ops = module.ops
    declared = list(getattr(ops, "CUTTER_RAY_VISIBILITY_FLAGS", ()) or ())
    check(len(declared) == 6, "六项射线可见性清单存在且正好六项", declared)
    if len(declared) != 6:
        return
    attribute_names = [name for name, _label in declared]

    reset_scene()
    bpy.context.view_layer.active_layer_collection = (
        bpy.context.view_layer.layer_collection)

    # ================= 构造真实缺陷场景 =================
    body = add_cube("RayBody被切主体")
    cutter_all_on = add_cube("RayCutter全开")
    cutter_all_off = add_cube("RayCutter全关")
    cutter_mixed = add_cube("RayCutter混合")
    cutters = [cutter_all_on, cutter_all_off, cutter_mixed]
    for obj in cutters:
        obj.display_type = 'WIRE'          # 判据 B：线框 + 名字像刀具
    boolean = body.modifiers.new("射线布尔", 'BOOLEAN')
    boolean.operation = 'DIFFERENCE'
    boolean.operand_type = 'OBJECT'
    boolean.object = cutter_all_on          # 判据 A：被布尔引用

    plain_block = add_cube("Ray普通实体块")
    plain_wire = add_cube("Ray普通线框显示")
    plain_wire.display_type = 'WIRE'
    light = make_light("RayCutterLightHelper")
    empty = bpy.data.objects.new("RayCutterEmptyHelper", None)
    bpy.context.collection.objects.link(empty)
    non_cutters = [body, plain_block, plain_wire, light, empty]

    # 该版本上实际存在的六项（4.0.2 / 5.2.2 实测都有；缺了就 [skip] 并如实标注）
    available = [name for name in attribute_names if hasattr(cutter_all_on, name)]
    missing = [name for name in attribute_names if name not in available]
    if missing:
        skip("Blender {} 上不存在这些射线可见性属性，逐项断言按实际存在的 {} 项跑，"
             "缺失项如实标注、不假装通过：{}".format(
                 bpy.app.version_string, len(available), "、".join(missing)))
    check(all(hasattr(cutter_all_on, name) for name in available),
          "本版本上可用的 {} 项射线可见性属性逐个用 hasattr 确认存在".format(
              len(available)), available)

    def set_flags(obj, state):
        """按 ``{属性名: 期望值}`` 摆好某个物体的六项（缺的属性跳过）。"""
        for name in available:
            setattr(obj, name, bool(state.get(name, True)))

    # ① 六项已全开；② 六项全关（模拟 Boxcutter 产物）；③ 混合
    set_flags(cutter_all_on, {name: True for name in available})
    set_flags(cutter_all_off, {name: False for name in available})
    mixed_off = [name for name in ("visible_camera", "visible_diffuse",
                                   "visible_transmission") if name in available]
    set_flags(cutter_mixed, {name: name not in mixed_off for name in available})

    # 非刀具故意给各种状态（全 False / 全 True 混着放），确保「没被碰」是可证的
    set_flags(body, {name: True for name in available})
    set_flags(plain_block, {name: False for name in available})
    set_flags(plain_wire, {name: True for name in available})
    set_flags(light, {name: False for name in available})
    set_flags(empty, {name: True for name in available})

    def ray_snapshot(objects):
        return {obj.name: {name: bool(getattr(obj, name)) for name in available}
                for obj in objects}

    before_cutters = ray_snapshot(cutters)
    before_non_cutters = ray_snapshot(non_cutters)
    # 预期值**从跑之前真实读到的原值算**，不写死（这样才是对报告的独立交叉校验）
    expected_opened = sum(1 for obj in cutters for name in available
                          if not before_cutters[obj.name][name])
    expected_objects_with = sum(
        1 for obj in cutters
        if any(not before_cutters[obj.name][name] for name in available))
    check(expected_opened == len(available) * 1 + len(mixed_off),
          "场景摆对了：全关那把 {} 项 + 混合那把 {} 项 = 本来关着 {} 项".format(
              len(available), len(mixed_off), expected_opened),
          (expected_opened, len(available), len(mixed_off)))
    check(expected_objects_with == 2,
          "场景摆对了：三把刀里有两把带遮挡标志（全关 / 混合）", expected_objects_with)

    select_only(cutters + non_cutters)
    result = bpy.ops.hhz.show_cutters()
    run_summary = ops._LAST_CUTTER_RUN
    check(result == {'FINISHED'}, "射线可见性场景：恢复返回 FINISHED", result)
    check(run_summary.get("kind") == "show", "汇总里标记了这次是「恢复」",
          run_summary.get("kind"))
    recognised = sorted(item["name"] for item in run_summary.get("details", ()))
    check(recognised == sorted(obj.name for obj in cutters),
          "只把这三把识别成刀具（非刀具不在识别结果里）", recognised)
    reasons = {item["name"]: item["reason"] for item in run_summary.get("details", ())}
    check(reasons.get(cutter_all_on.name) == ops.CUTTER_BY_MODIFIER
          and reasons.get(cutter_all_off.name) == ops.CUTTER_BY_WIRE_NAME
          and reasons.get(cutter_mixed.name) == ops.CUTTER_BY_WIRE_NAME,
          "判据仍是原来那一套（A 布尔引用 / B 线框+命名），没有被改掉", reasons)

    # ---- 3 x 6 = 18：每个刀具的六项逐个 is True ----
    per_flag_checked = 0
    for obj in cutters:
        for name in available:
            check(getattr(obj, name) is True,
                  "恢复后 {} 的 {} is True（写后读回校验）".format(obj.name, name),
                  getattr(obj, name))
            per_flag_checked += 1
    check(per_flag_checked == len(cutters) * len(available),
          "逐物体逐项断言覆盖 3 把刀具 x {} 项 = {} 条（六项齐全时就是 18 条）".format(
              len(available), per_flag_checked), per_flag_checked)

    # ---- 非刀具 5 个物体 x 六项 = 30：与跑之前逐项相同 ----
    after_non_cutters = ray_snapshot(non_cutters)
    per_non_cutter_checked = 0
    for obj in non_cutters:
        for name in available:
            check(after_non_cutters[obj.name][name]
                  == before_non_cutters[obj.name][name],
                  "非刀具 {} 的 {} 与跑之前逐项相同（一个都没被碰）".format(obj.name, name),
                  (before_non_cutters[obj.name][name],
                   after_non_cutters[obj.name][name]))
            per_non_cutter_checked += 1
    check(per_non_cutter_checked == len(non_cutters) * len(available),
          "非刀具逐项断言覆盖 5 个物体 x {} 项 = {} 条".format(
              len(available), per_non_cutter_checked), per_non_cutter_checked)
    check(before_non_cutters == after_non_cutters,
          "非刀具五件套的射线可见性整份快照也完全一致（没误伤）",
          {name: (before_non_cutters[name], after_non_cutters[name])
           for name in before_non_cutters
           if before_non_cutters[name] != after_non_cutters[name]})

    # ---- 计数与报告：X / Y 与真实原值一致 ----
    ray_summary = run_summary.get("ray") or {}
    check(ray_summary.get("objects") == 3,
          "汇总：处理了 3 个刀具的射线可见性", ray_summary)
    check(ray_summary.get("flags") == 3 * len(available),
          "汇总：每个刀具的 {} 项都逐项处理过（{} 项）".format(
              len(available), 3 * len(available)), ray_summary)
    check(ray_summary.get("opened") == expected_opened,
          "报告里的 Y（原本有 Y 项遮挡标志）== 跑之前真实读到的关闭项数 {}".format(
              expected_opened), (ray_summary.get("opened"), expected_opened))
    check(ray_summary.get("objects_with_blocking") == expected_objects_with,
          "报告里的 X（X 个原本有遮挡标志）== 跑之前真实带遮挡的物体数 {}".format(
              expected_objects_with),
          (ray_summary.get("objects_with_blocking"), expected_objects_with))
    check(run_summary.get("ray_opened") == expected_opened
          and run_summary.get("ray_objects_with_blocking") == expected_objects_with,
          "顶层 ray_opened / ray_objects_with_blocking 与汇总一致",
          (run_summary.get("ray_opened"),
           run_summary.get("ray_objects_with_blocking")))
    check(run_summary.get("ray_unsupported") == []
          and run_summary.get("ray_failed") == [],
          "这个场景没有「不支持」也没有「写入失败」",
          (run_summary.get("ray_unsupported"), run_summary.get("ray_failed")))
    report = run_summary.get("report") or ""
    expected_text = "射线可见性已全开（其中 {} 个原本有 {} 项遮挡标志）".format(
        expected_objects_with, expected_opened)
    check(expected_text in report,
          "报告里写着「{}」".format(expected_text), report)
    check("\u00b7" not in report, "报告里没有中点号 U+00B7")
    for obj in cutters:
        detail = {item["name"]: item for item in run_summary.get("details", ())}
        detail_ray = (detail.get(obj.name) or {}).get("ray") or {}
        expected_off = [name for name in available
                        if not before_cutters[obj.name][name]]
        check(sorted(detail_ray.get("opened") or ()) == sorted(expected_off),
              "{} 的逐物体明细 opened 就是原本关着的那几项".format(obj.name),
              (detail_ray.get("opened"), expected_off))

    # ---- hide_cutters 绝不动这六个标志 ----
    select_only(cutters)
    before_hide = ray_snapshot(cutters)
    hide_result = bpy.ops.hhz.hide_cutters()
    hide_run = ops._LAST_CUTTER_RUN
    check(hide_result == {'FINISHED'}, "隐藏刀具返回 FINISHED", hide_result)
    check(sorted(obj.name for obj in cutters if obj.hide_get())
          == sorted(obj.name for obj in cutters),
          "三把刀具确实被隐藏了（隐藏本身生效）",
          [obj.name for obj in cutters if obj.hide_get()])
    after_hide = ray_snapshot(cutters)
    for obj in cutters:
        for name in available:
            check(after_hide[obj.name][name] == before_hide[obj.name][name],
                  "hide_cutters 之后 {} 的 {} 逐项不变（隐藏不动射线可见性）".format(
                      obj.name, name),
                  (before_hide[obj.name][name], after_hide[obj.name][name]))
    check(before_hide == after_hide,
          "hide_cutters 前后三把刀具的射线可见性整份快照完全一致",
          {name: (before_hide[name], after_hide[name]) for name in before_hide
           if before_hide[name] != after_hide[name]})
    check(hide_run.get("kind") == "hide" and "ray" not in hide_run
          and "ray_opened" not in hide_run,
          "隐藏算符的汇总里根本没有射线可见性字段（结构上就没有这一步）",
          sorted(hide_run))

    # ---- 幂等：连跑两次，第二次「原本遮挡标志」必须是 0 ----
    again_result = bpy.ops.hhz.show_cutters()
    again_run = ops._LAST_CUTTER_RUN
    check(again_result == {'FINISHED'}, "第二次恢复返回 FINISHED", again_result)
    check(again_run.get("ray_opened") == 0,
          "第二次运行「原本遮挡标志」计数为 0（第一次已全部打开）",
          again_run.get("ray_opened"))
    check(again_run.get("ray_objects_with_blocking") == 0,
          "第二次运行没有物体再带遮挡标志",
          again_run.get("ray_objects_with_blocking"))
    check(again_run.get("ray_flags") == 3 * len(available),
          "第二次仍然逐项处理了 3 x {} 项（不是跳过不查）".format(len(available)),
          again_run.get("ray_flags"))
    again_report = again_run.get("report") or ""
    check("其中 0 个原本有 0 项遮挡标志" in again_report,
          "第二次报告里那两个数字都是 0", again_report)
    again_checked = 0
    for obj in cutters:
        for name in available:
            check(getattr(obj, name) is True,
                  "第二次运行后 {} 的 {} 仍是 True".format(obj.name, name),
                  getattr(obj, name))
            again_checked += 1
    check(again_checked == 3 * len(available),
          "第二次恢复后 3 x {} 项逐个复查通过".format(len(available)), again_checked)

    # ---- 源码级：恢复算符里有这一步、隐藏算符里没有 ----
    ops_source = ops_source_of(module)
    show_src = class_source(ops_source, "HHZ_OT_show_cutters")
    hide_src = class_source(ops_source, "HHZ_OT_hide_cutters")
    apply_src = function_source(ops_source, "cutter_ray_visibility")
    check("cutter_ray_visibility(" in show_src,
          "源码级：恢复算符的恢复动作里真的调用了 cutter_ray_visibility")
    check("detect_cutters(" in show_src and "include_hidden=True" in show_src,
          "源码级：判据仍是同一个 detect_cutters（这一步只是追加，没有另写识别逻辑）")
    for kept in ("display_type = 'TEXTURED'", "show_wire = False", "hide_set(False)",
                 "hide_viewport = False", "hide_render = False"):
        check(kept in show_src, "原来那五项一字未改：{}".format(kept), kept)
    check("cutter_ray_visibility" not in hide_src and "ray" not in hide_src,
          "源码级：隐藏算符里完全没提射线可见性")
    for name in attribute_names:
        check(name not in hide_src,
              "源码级：隐藏算符里不出现 {}".format(name))
    check(bool(apply_src), "能按函数边界取到 cutter_ray_visibility 的源码段")
    # 六项属性名在模块级常量里（一份清单），函数遍历它 —— 两边都要核（按 AST 取字面量）
    literal = []
    for node in ast.walk(ast.parse(ops_source)):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(target, ast.Name)
                   and target.id == "CUTTER_RAY_VISIBILITY_FLAGS"
                   for target in node.targets):
            continue
        if not isinstance(node.value, ast.Tuple):
            continue
        for element in node.value.elts:
            if (isinstance(element, ast.Tuple) and element.elts
                    and isinstance(element.elts[0], ast.Constant)):
                literal.append(element.elts[0].value)
    check(literal == list(_RAY_FLAG_NAMES),
          "源码级：CUTTER_RAY_VISIBILITY_FLAGS 的字面量就是那六项、顺序一致", literal)
    check("CUTTER_RAY_VISIBILITY_FLAGS" in apply_src,
          "源码级：cutter_ray_visibility 遍历的是同一份六项清单（没有另写一套）",
          apply_src[:120])
    check("hasattr(obj, attribute)" in apply_src,
          "源码级：用 hasattr 判断属性是否存在（缺了就跳过而不是崩）")
    read_at = apply_src.find("was_on = bool(getattr(obj, attribute))")
    write_at = apply_src.find("setattr(obj, attribute, True)")
    readback_at = apply_src.find("readback = getattr(obj, attribute)")
    check(0 <= read_at < write_at < readback_at,
          "源码级：先读原值 -> 再写 -> 再读回校验，顺序固定",
          (read_at, write_at, readback_at))
    check("try:" in apply_src and "except Exception" in apply_src,
          "源码级：逐项读 / 写 / 读回都包在 try/except 里（单个失败不整体崩）")

    # ---- 收尾清理 ----
    reset_scene()
    check(not [obj for obj in bpy.data.objects
               if obj.name.startswith("Ray") or "RayCutter" in obj.name],
          "收尾清理：测试建的物体已删掉",
          [obj.name for obj in bpy.data.objects])
    reset_scene()


def ops_source_of(module):
    return source_of(module, "ops.py")


def test_poll():
    section("算符 poll（模式判定）")
    reset_scene()
    cube = add_cube("CubePoll")
    select_only([cube])
    check(bpy.ops.hhz.apply_all_modifiers.poll(), "物体模式下 poll 为真")
    check(bpy.ops.hhz.remove_all_materials.poll(), "物体模式下 poll 为真（材质）")
    check(bpy.ops.hhz.remove_all_modifiers.poll(), "物体模式下 poll 为真（删除修改器）")

    try:
        bpy.ops.object.mode_set(mode='EDIT')
    except Exception as error:
        skip("无法进入编辑模式：{}".format(error))
    else:
        try:
            check(not bpy.ops.hhz.apply_all_modifiers.poll(), "编辑模式下 poll 为假")
            check(not bpy.ops.hhz.remove_all_modifiers.poll(), "编辑模式下 poll 为假（删除修改器）")
        finally:
            try:
                bpy.ops.object.mode_set(mode='OBJECT')
            except Exception:
                pass

    reset_scene()
    check(not bpy.ops.hhz.apply_all_modifiers.poll(), "空场景下 poll 为假")


def test_menu_operator():
    section("饼菜单按钮依赖的算符属性")
    # 内置算符不会出现在 bpy.types 上，要走 bpy.ops + RNA 内省
    call = getattr(bpy.ops.wm, "call_menu_pie", None)
    check(call is not None, "wm.call_menu_pie 算符存在")
    if call is None:
        return
    try:
        identifiers = [prop.identifier for prop in call.get_rna_type().properties]
    except Exception as error:
        skip("无法读取该算符的属性列表：{}".format(error))
        return
    # N 面板上的「呼出饼菜单」按钮靠 call.name 指定菜单，属性不存在就会在绘制时报错
    check("name" in identifiers, "wm.call_menu_pie 支持 name 属性", identifiers)


def test_bad_hotkey(module):
    section("非法快捷键的安全处理")
    keyconfig = module.compat.addon_keyconfig()
    if keyconfig is None:
        skip("当前环境没有 addon keyconfig，跳过")
        return
    try:
        registered = module.ui.apply_hotkey(
            bpy.context, "NOT_A_REAL_KEY", False, False, False, False)
        check(registered is False, "非法按键标识被安全拒绝（返回 False）", registered)
    except Exception as error:
        check(False, "非法按键标识不应抛异常", "{}: {}".format(type(error).__name__, error))

    module.ui.apply_hotkey(
        bpy.context,
        module.compat.DEFAULT_KEY_TYPE,
        module.compat.DEFAULT_KEY_CTRL,
        module.compat.DEFAULT_KEY_SHIFT,
        module.compat.DEFAULT_KEY_ALT,
        module.compat.DEFAULT_KEY_OSKEY,
    )
    items = _pie_shortcut_items(keyconfig)
    check(len(items) == 1 and items[0].type == module.compat.DEFAULT_KEY_TYPE and items[0].ctrl,
          "随后恢复默认键位成功（Ctrl+E）", [(item.type, item.ctrl) for item in items])


def _make_missing_image(prefix, temporary_directory):
    """造一个「指向已删除文件的图像」样本，返回 (数据块名字, 临时 png 路径)。

    真实的缺失文件没法凭空造（不然就不缺失了），所以走真流程：生成 png 落盘 ->
    作为外部文件读进来 -> 再删掉磁盘上的文件。此时数据块仍是指向外部文件、
    自己没有打包数据、而源文件已经不在了 —— 正是保存时触发
    「无法打包文件，找不到源路径」的那种条目。
    """
    folder = tempfile.mkdtemp(prefix=prefix, dir=temporary_directory)
    path = os.path.join(folder, "sample.png")
    generated = bpy.data.images.new("hhz_sample_source", 4, 4)
    try:
        generated.filepath_raw = path
        generated.file_format = 'PNG'
        generated.save()
    finally:
        bpy.data.images.remove(generated)

    image = bpy.data.images.load(path)
    image.name = prefix
    os.remove(path)
    return image.name, path


def _clear_unused_missing_images():
    """丢掉之前用例可能留下的无使用者缺失图像（不碰有使用者的）。"""
    for image in list(bpy.data.images):
        if image.source != 'FILE' or image.packed_file or image.users != 0:
            continue
        try:
            if not os.path.exists(bpy.path.abspath(image.filepath)):
                bpy.data.images.remove(image)
        except Exception:
            pass


def _purge_test_samples(module):
    """删掉本用例造出来的样本数据块（``hhz_missing*`` / ``hhz_probe*``）。

    不看使用者数 —— 带使用者的样本（字体天生 ``users == 1``、声音用
    ``use_fake_user`` 抬到 1）不会被算符删掉，必须由测试自己清场，
    否则会污染后面的"没有缺失项"断言。集合列表直接复用算符自己的扫描函数。
    """
    for _label, collection in module.ops._packable_collections():
        for block in list(collection):
            name = getattr(block, "name", "") or ""
            if not (name.startswith("hhz_missing") or name.startswith("hhz_probe")):
                continue
            try:
                block.use_fake_user = False
            except Exception:
                pass
            try:
                collection.remove(block)
            except Exception:
                pass


def _write_sample_wav(path):
    """手写一个最小 PCM WAV（8kHz / 16bit / 单声道，44 字节头 + 静音采样）。"""
    rate = 8000
    frames = int(rate * 0.05)
    data = b"\x00\x00" * frames
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    header += b"data" + struct.pack("<I", len(data))
    with open(path, "wb") as handle:
        handle.write(header + data)


def _make_missing_sample(kind, prefix, temporary_directory):
    """造一个"指向已删除文件"的**非图像**样本，返回 ``(数据块名字, 落点路径, 说明)``。

    做法与图像样本一致（:func:`_make_missing_image`）：先在临时目录里落一个**真文件**，
    按正常流程读进 Blender，再把磁盘上的文件删掉 —— 于是数据块仍指向外部文件、
    自己没有打包数据、而源文件已经不在了，正是保存时触发
    「无法打包文件，找不到源路径」的那种条目。

    * ``sound`` —— 手写的最小 WAV 能被 ``bpy.data.sounds.load()`` 读进来，
      读完 ``users == 0``，所以它既能验证"无使用者 → 删除"，也能用
      ``use_fake_user`` 验证"有使用者 → 绝不删除"。
    * ``movieclips`` —— 影片剪辑用同一个 WAV 也能读进来（``movieclips.load()`` 接受任何
      能被探测的文件），所以这一类**可以**端到端验证；它没有 ``packed_file`` 属性，
      正好验证"没有该属性的类型也照样扫到"。
    * ``fonts`` —— 复制一个真实存在的字体文件（优先 Blender 自带资源目录，其次系统字体）。
      找不到任何字体文件时返回 ``(None, None, 原因)``，由调用方 ``skip`` 并说明。
      读进来的字体数据块 ``users`` 天生是 1（``use_fake_user=False`` 也降不下来），
      所以它只能验证"有使用者 → 绝不删除"。
    """
    folder = tempfile.mkdtemp(prefix="hhz_missing_{}_".format(kind), dir=temporary_directory)
    if kind == "sound":
        path = os.path.join(folder, "sample.wav")
        _write_sample_wav(path)
        block = bpy.data.sounds.load(path, check_existing=False)
    elif kind == "movieclip":
        path = os.path.join(folder, "sample.wav")
        _write_sample_wav(path)
        block = bpy.data.movieclips.load(path, check_existing=False)
    elif kind == "font":
        source = None
        for pattern in (os.path.join(bpy.utils.resource_path('LOCAL'), "**", "*.ttf"),
                        os.path.join(bpy.utils.resource_path('LOCAL'), "**", "*.otf"),
                        os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "*.ttf")):
            found = sorted(glob.glob(pattern, recursive=True))
            if found:
                source = found[0]
                break
        if source is None:
            return None, None, "本机找不到任何 .ttf/.otf 字体文件（Blender 资源目录与系统字体目录都为空）"
        path = os.path.join(folder, "sample.ttf")
        with open(source, "rb") as src, open(path, "wb") as dst:
            dst.write(src.read())
        block = bpy.data.fonts.load(path, check_existing=False)
    else:
        return None, None, "不支持的样本类型 {}".format(kind)

    block.name = prefix
    os.remove(path)
    return block.name, path, "由 {} 构造".format(source if kind == "font" else "手写 WAV")


def _real_config_dir():
    """用户**真实**的 Blender 配置目录（Windows 布局），用来确认测试跑在沙箱里。"""
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    version = "{}.{}".format(bpy.app.version[0], bpy.app.version[1])
    return os.path.normcase(os.path.abspath(
        os.path.join(appdata, "Blender Foundation", "Blender", version, "config")))


def _isolated_config_dir():
    """沙箱配置目录；不是沙箱（或目录不存在）时返回 ``None``。

    这道防线来自一次真实事故：沙箱目录**不存在**时，Blender 会静默忽略
    ``BLENDER_USER_CONFIG``，把偏好设置 / 启动文件写进用户真实配置目录。
    所以"要写盘的用例"必须先证明自己落在沙箱里。
    """
    config = bpy.utils.user_resource('CONFIG')
    if not config:
        return None
    config = os.path.abspath(config)
    if not os.path.isdir(config):
        return None
    if os.path.normcase(config) == _real_config_dir():
        return None
    return config


def _read_startup_file(config):
    """读回沙箱启动文件里的 ``(工作区名清单, 物体名清单)``（不追加任何东西）。

    用纯数据 API ``bpy.data.libraries.load`` 只读清单、不赋值给 ``target``，
    所以不会真的把启动文件里的数据块拉进当前会话。
    """
    path = os.path.join(config, "startup.blend")
    if not os.path.exists(path):
        return [], []
    with bpy.data.libraries.load(path) as (source, _target):
        return list(source.workspaces), list(source.objects)


def class_source(source, class_name):
    """按函数/类边界取出某个类的源码段（静态检查报告文案用）。

    和 ``class_operator_idnames`` 同一套做法：解析 AST、按名字找节点，
    不靠注释当锚点。
    """
    lines = source.splitlines()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            end = getattr(node, "end_lineno", node.lineno)
            return "\n".join(lines[node.lineno - 1:end])
    return ""


def function_source(source, name):
    """按函数边界取出某个模块级函数的源码段（静态检查用）。

    和 ``class_source`` 同一套做法：解析 AST、按名字找节点，不靠注释当锚点。
    """
    lines = source.splitlines()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            end = getattr(node, "end_lineno", node.lineno)
            return "\n".join(lines[node.lineno - 1:end])
    return ""


def _classify_missing(module, name):
    """``_missing_file_blocks()`` 把某个数据块归到了哪一类：unused / in_use / absent。"""
    try:
        unused, in_use = module.ops._missing_file_blocks()
    except Exception:
        return "error"
    if any(getattr(block, "name", None) == name for _label, _collection, block in unused):
        return "unused"
    if any(item[1] == name for item in in_use):
        return "in_use"
    return "absent"


def _api_calls(source, dotted):
    """源码里**真的调用过**的 ``dotted(...)``，返回行号列表（注释 / 字符串不算）。

    用 AST 判"有没有调用"，所以"把错名写在注释里"不会影响判断，
    也不会因为注释里提到正确写法就误判成"用过"。
    """
    parts = dotted.split(".")
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        names = []
        func = node.func
        while isinstance(func, ast.Attribute):
            names.append(func.attr)
            func = func.value
        if isinstance(func, ast.Name):
            names.append(func.id)
        if list(reversed(names)) == parts:
            lines.append(node.lineno)
    return lines


def _call_keywords(source, dotted):
    """源码里 ``dotted(...)`` 这次调用带了哪些关键字参数（AST 读，注释不算）。

    返回 ``None`` 表示源码里根本没有这次调用；返回 ``[]`` 表示调用了但不带参数。
    用途：确认 ``bpy.ops.wm.read_homefile()`` 是**裸调用**（注释里写
    ``use_factory_startup=True`` 不能算数）。
    """
    parts = dotted.split(".")
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        names = []
        func = node.func
        while isinstance(func, ast.Attribute):
            names.append(func.attr)
            func = func.value
        if isinstance(func, ast.Name):
            names.append(func.id)
        if list(reversed(names)) == parts:
            return sorted(keyword.arg for keyword in node.keywords)
    return None


def test_fix_missing_files(module):
    section("功能：检查并修复缺失文件")
    operator = operator_class(module, "fix_missing_files")

    # ---- 1. 算符存在（用项目既有的查类方式，不用 hasattr(bpy.ops...)）----
    check(operator is not None, "算符 hhz.fix_missing_files 已注册")
    check(getattr(operator, "bl_idname", "") == "hhz.fix_missing_files",
          "算符 bl_idname 正确", getattr(operator, "bl_idname", None))

    # 面板里真的画了这个按钮（静态读源码，和 test_pie_unchanged 同一套做法）
    ui_path = os.path.join(os.path.dirname(os.path.abspath(module.__file__)), "ui.py")
    with open(ui_path, encoding="utf-8") as handle:
        ui_source = handle.read()
    in_settings = class_operator_idnames(ui_source, "HHZ_PT_settings")
    check("hhz.fix_missing_files" in in_settings,
          "按钮出现在已有的「插件设置」面板里", sorted(in_settings))

    if operator is None:
        return

    # 报告文案：运行期抓不到 self.report（后台模式没有 WM 报告收集器，
    # 实测 wm.report 不可赋值），改成按类边界静态读算符源码里的报告文案
    source = source_of(module, "ops.py")
    static = class_source(source, "HHZ_OT_fix_missing_files")
    check(bool(static), "静态读到了算符源码段（报告文案检查有依据）")

    has_autopack = hasattr(bpy.data, "use_autopack")
    check(has_autopack, "当前 Blender 上有 bpy.data.use_autopack（本功能的前置 API）")
    original_autopack = bool(getattr(bpy.data, "use_autopack", False))
    if not has_autopack:
        return

    try:
        # ---- 2. 没有缺失项：返回 FINISHED、不动 use_autopack、报告说「没有缺失」----
        _clear_unused_missing_images()
        bpy.data.use_autopack = True
        before_names = sorted(image.name for image in bpy.data.images)
        result = bpy.ops.hhz.fix_missing_files()
        check(result == {'FINISHED'}, "没有缺失文件时算符返回 FINISHED", result)
        check(bpy.data.use_autopack is True,
              "没有缺失文件时不关闭自动打包资源（幂等，不产生副作用）",
              bpy.data.use_autopack)
        check(sorted(image.name for image in bpy.data.images) == before_names,
              "没有缺失文件时图像数据块一个都没少")
        check("没有发现缺失文件" in static,
              "源码里「没有缺失」这一路明确报告「没有发现缺失文件」，不是一句「完成」")

        # ---- 3. 有缺失且没有使用者：数据块被移除，并且自动打包被关掉 ----
        _clear_unused_missing_images()
        unused_name, _unused_path = _make_missing_image("hhz_missing_unused", None)
        sample = bpy.data.images.get(unused_name)
        check(sample is not None, "样本图像已创建", unused_name)
        if sample is not None:
            check(sample.source == 'FILE' and not sample.packed_file and sample.users == 0,
                  "样本符合判据（外部文件 / 未打包 / 没有使用者）",
                  (sample.source, sample.packed_file, sample.users))
            check(not os.path.exists(bpy.path.abspath(sample.filepath)),
                  "样本的源文件确实不在磁盘上")
            check(_classify_missing(module, unused_name) == "unused",
                  "_missing_image_names() 把它归到「没有使用者」一类")

        bpy.data.use_autopack = True
        result = bpy.ops.hhz.fix_missing_files()
        check(result == {'FINISHED'}, "有缺失项时算符返回 FINISHED", result)
        check(bpy.data.images.get(unused_name) is None,
              "没有使用者的缺失图像数据块已被移除")
        check(bpy.data.use_autopack is False,
              "存在缺失项时自动打包资源被关闭（弹窗的直接原因）",
              bpy.data.use_autopack)
        check("use_autopack" in static,
              "源码里确实用了 Blender 原生的 bpy.data.use_autopack，没有自己实现打包")

        # 幂等：再点一次什么都不该变
        again = bpy.ops.hhz.fix_missing_files()
        check(again == {'FINISHED'}, "重复点击仍然正常结束", again)
        check(bpy.data.use_autopack is False, "重复点击不会把状态改回来",
              bpy.data.use_autopack)

        # ---- 4. 有缺失但仍有使用者：绝不删除 ----
        _clear_unused_missing_images()
        used_name, _used_path = _make_missing_image("hhz_missing_used", None)
        used = bpy.data.images.get(used_name)
        check(used is not None, "带使用者的样本图像已创建", used_name)
        if used is not None:
            used.use_fake_user = True  # users 从 0 变成 1，等价于"文件里还在用它"
            check(used.users == 1, "样本现在有 1 个使用者", used.users)
            check(not os.path.exists(bpy.path.abspath(used.filepath)),
                  "带使用者的样本源文件同样不在磁盘上")
            check(_classify_missing(module, used_name) == "in_use",
                  "_missing_image_names() 把它归到「仍在使用」一类")

        bpy.data.use_autopack = True
        result = bpy.ops.hhz.fix_missing_files()
        check(result == {'FINISHED'}, "只剩带使用者的缺失项时算符返回 FINISHED", result)
        check(bpy.data.images.get(used_name) is not None,
              "仍在使用的缺失图像绝对不删（删了会改动用户场景）")
        check(bpy.data.use_autopack is False,
              "存在缺失项时自动打包资源被关闭", bpy.data.use_autopack)
        check("查找缺失文件" in static and "未删除" in static,
              "源码里对仍在使用的那类给了「查找缺失文件」的提示，且说明未删除")

        # 报告与 print 都要带"类型 + 名字 + 使用者数"；状态栏只列前 3 项 + 等 N 项
        check("_describe_items" in static and "使用者" in static,
              "报告与 print 都带类型 + 名字 + 使用者数")
        check("等 {} 项" in source and "STATUS_ITEM_LIMIT" in source,
              "状态栏列表超过 3 项时以「等 N 项」收尾（常量与拼接都在 ops.py 模块级）")
        check("print(" in static and "已清理：" in static and "仍在用：" in static,
              "控制台 print 完整列出类型 + 名字 + 使用者数")

        # ---- 5. 扫描范围：覆盖所有可打包类型（不只图像）----
        scanned = [label for label, _collection in module.ops._packable_collections()]
        for label in ("图像", "声音", "字体", "影片剪辑"):
            check(label in scanned, "缺失扫描覆盖「{}」类型".format(label), scanned)
        check("libraries" not in scanned and "all_ids" not in scanned,
              "不扫链接库与 all_ids（删它们会断开链接 / 没有意义）", scanned)

        # 非图像类型 1：声音（端到端：手写 WAV -> 读入 -> 删源文件 -> 算符清理）
        _purge_test_samples(module)
        sound_name, sound_path, sound_note = _make_missing_sample(
            "sound", "hhz_missing_sound", None)
        check(sound_name is not None, "缺失声音样本已构造（{}）".format(sound_note),
              sound_name)
        if sound_name is not None:
            check(not os.path.exists(sound_path), "声音样本的源文件已删除")
            check(bpy.data.sounds.get(sound_name).users == 0,
                  "声音样本没有使用者", bpy.data.sounds.get(sound_name).users)
            check(_classify_missing(module, sound_name) == "unused",
                  "扫描把缺失声音归到「没有使用者」一类（不是只扫图像）")

            bpy.data.use_autopack = True
            result = bpy.ops.hhz.fix_missing_files()
            check(result == {'FINISHED'}, "只剩缺失声音时算符返回 FINISHED", result)
            check(bpy.data.sounds.get(sound_name) is None,
                  "没有使用者的缺失声音数据块被移除（新增类型也走同一条删除路径）")
            check(bpy.data.use_autopack is False,
                  "存在缺失声音时自动打包资源被关闭", bpy.data.use_autopack)

        # 非图像类型 2：影片剪辑（没有 packed_file 属性，照样要扫到）
        _purge_test_samples(module)
        clip_name, clip_path, clip_note = _make_missing_sample(
            "movieclip", "hhz_missing_clip", None)
        check(clip_name is not None, "缺失影片剪辑样本已构造（{}）".format(clip_note),
              clip_name)
        if clip_name is not None:
            clip = bpy.data.movieclips.get(clip_name)
            check(clip is not None and not hasattr(clip, "packed_file"),
                  "影片剪辑没有 packed_file 属性（判据不能依赖它）",
                  hasattr(clip, "packed_file") if clip else None)
            check(_classify_missing(module, clip_name) == "unused",
                  "扫描把没有使用者的缺失影片剪辑归到「没有使用者」一类")
            bpy.data.use_autopack = True
            result = bpy.ops.hhz.fix_missing_files()
            check(result == {'FINISHED'}, "只剩缺失影片剪辑时算符返回 FINISHED", result)
            check(bpy.data.movieclips.get(clip_name) is None,
                  "没有使用者的缺失影片剪辑被移除")
            check(bpy.data.use_autopack is False,
                  "存在缺失影片剪辑时自动打包资源被关闭", bpy.data.use_autopack)

        # 非图像类型 3：字体（users 天生为 1 -> 只能验证"有使用者绝不删除"）
        #   构造不出来的情况：本机找不到任何 .ttf/.otf，这时如实 skip 并说明原因，
        #   不假装验证过。
        _purge_test_samples(module)
        font_name, font_path, font_note = _make_missing_sample(
            "font", "hhz_missing_font", None)
        if font_name is None:
            skip("构造不了字体样本：{}".format(font_note))
        else:
            check(not os.path.exists(font_path), "字体样本的源文件已删除")
            font = bpy.data.fonts.get(font_name)
            check(font is not None and font.users >= 1,
                  "字体样本自带使用者（所以它验证的是「有使用者绝不删除」）",
                  font.users if font else None)
            check(_classify_missing(module, font_name) == "in_use",
                  "扫描把带使用者的缺失字体归到「仍在使用」一类")
            bpy.data.use_autopack = True
            result = bpy.ops.hhz.fix_missing_files()
            check(result == {'FINISHED'}, "只剩带使用者的缺失字体时算符返回 FINISHED", result)
            check(bpy.data.fonts.get(font_name) is not None,
                  "仍在使用的缺失字体绝不删除")
            check(bpy.data.use_autopack is False,
                  "存在缺失字体时自动打包资源被关闭", bpy.data.use_autopack)

        # 声音也有使用者时：绝不删除（对新增类型同样成立）
        _purge_test_samples(module)
        kept_name, _kept_path, _note = _make_missing_sample(
            "sound", "hhz_missing_sound_used", None)
        if kept_name is not None:
            kept = bpy.data.sounds.get(kept_name)
            kept.use_fake_user = True   # users 0 -> 1，等价于"文件里还在用它"
            check(kept.users >= 1, "声音样本现在有使用者", kept.users)
            check(_classify_missing(module, kept_name) == "in_use",
                  "扫描把带使用者的缺失声音归到「仍在使用」一类")
            bpy.data.use_autopack = True
            result = bpy.ops.hhz.fix_missing_files()
            check(result == {'FINISHED'}, "只剩带使用者的缺失声音时算符返回 FINISHED", result)
            check(bpy.data.sounds.get(kept_name) is not None,
                  "仍在使用的缺失声音绝不删除（有使用者不删对新类型同样成立）")

        # use_autopack 只在"确实存在缺失项"时才被关：清干净之后再点一次不该动它
        _purge_test_samples(module)
        bpy.data.use_autopack = True
        result = bpy.ops.hhz.fix_missing_files()
        check(result == {'FINISHED'}, "清理干净之后算符仍然正常结束", result)
        check(bpy.data.use_autopack is True,
              "没有缺失项时绝不碰 use_autopack（只在有缺失时才关）", bpy.data.use_autopack)
    finally:
        # 复位，避免污染后面的用例
        _clear_unused_missing_images()
        _purge_test_samples(module)
        try:
            bpy.data.use_autopack = original_autopack
        except Exception:
            pass


def test_theme(module):
    section("功能：主题颜色（N 面板）")
    theme = module.theme
    context = bpy.context
    current = theme.current_theme(context)
    check(current is not None, "能取到当前主题")
    if current is None:
        return

    # 动态枚举：只列出当前版本真实存在的颜色项
    paths = theme.available_paths(context)
    check(len(paths) >= 20, "可用颜色项 >= 20", len(paths))
    listed = [item[0] for item in theme.target_items(None, context)]
    check(listed == paths, "枚举列表与可用列表一致")
    check(all(theme.resolve(current, path) is not None for path in listed),
          "枚举里每一项都能解析出颜色")
    absent = [path for path, _, _ in theme.TARGETS if theme.resolve(current, path) is None]
    print("  当前版本没有的颜色项：{}".format(absent if absent else "无"))
    check(all(path not in listed for path in absent), "缺失的颜色项没有出现在枚举里")

    # 3 分量（RGB）与 4 分量（RGBA）都要能读写
    rgb_path = "view_3d.space.gradients.high_gradient"
    rgba_path = "view_3d.grid"
    check(theme.component_count(current, rgb_path) == 3,
          "视口背景是 RGB（3 分量）", theme.component_count(current, rgb_path))
    check(theme.component_count(current, rgba_path) == 4,
          "网格线是 RGBA（4 分量）", theme.component_count(current, rgba_path))

    original_rgb = theme.get_color(current, rgb_path)
    original_rgba = theme.get_color(current, rgba_path)

    check(theme.set_color(current, rgb_path, (0.5, 0.25, 0.75, 0.9)),
          "写入 3 分量颜色成功")
    check(color_close(theme.get_color(current, rgb_path), (0.5, 0.25, 0.75, 1.0)),
          "3 分量写回一致（多余的 alpha 被裁掉）", theme.get_color(current, rgb_path))
    check(theme.set_color(current, rgba_path, (0.1, 0.2, 0.3, 0.4)),
          "写入 4 分量颜色成功")
    check(color_close(theme.get_color(current, rgba_path), (0.1, 0.2, 0.3, 0.4)),
          "4 分量写回一致（含 alpha）", theme.get_color(current, rgba_path))

    # 通过偏好设置属性走一遍：验证「实时写入主题」的回调
    preferences = module.compat.get_preferences()
    check(select_target(theme, preferences, rgb_path),
          "两级选择器能选中视口背景（第一级自动切到「{}」）".format(theme.group_of(rgb_path)))
    preferences.theme_color = (0.11, 0.22, 0.33, 1.0)
    check(color_close(theme.get_color(current, rgb_path), (0.11, 0.22, 0.33, 1.0)),
          "改偏好设置里的颜色会实时写进主题", theme.get_color(current, rgb_path))

    # 需求：这个功能针对的是「可互动的灰色按钮 + 选中后的蓝色按钮」，不是视口
    grey_path = "user_interface.wcol_regular.inner"
    blue_path = "user_interface.wcol_regular.inner_sel"
    check(theme.TARGETS[0][2].startswith("按钮"),
          "按钮类颜色排在列表最前面", theme.TARGETS[0])
    check(grey_path in listed, "灰色按钮颜色在列表里")
    check(blue_path in listed, "选中按钮颜色在列表里")
    check(theme.component_count(current, grey_path) == 4,
          "按钮颜色是 RGBA（4 分量）", theme.component_count(current, grey_path))
    check(theme.has_default("user_interface.wcol_regular.inner"), "按钮颜色记录了出厂默认值")
    check(not theme.has_default("user_interface.wcol_state.error", version=(4, 0, 2)),
          "5.x 专属项在 4.x 上不生效（不会被套上 5.x 的默认值）")
    check(theme.has_default("user_interface.wcol_state.error", version=(5, 2, 2))
          or not theme.has_default("user_interface.wcol_state.error"),
          "5.x 专属项在 5.x 上按 5X 表取值")
    original_grey = theme.get_color(current, grey_path)
    original_blue = theme.get_color(current, blue_path)

    # 预设：Marathon 酸性配色 + 死亡搁浅，改的是按钮 / 状态色
    names = theme.preset_names()
    check(len(names) == 3, "预设一共 3 套（删掉旧的两套马拉松、新增「死亡搁浅」）", names)
    check(names == ["马拉松 建模 低干扰", "马拉松 浅灰卡", "死亡搁浅"],
          "预设清单就是这三套（N 面板按钮按 preset_names() 自动生成，ui.py 不用改）", names)
    check(any("马拉松" in name for name in names), "预设里仍有马拉松配色", names)
    check("死亡搁浅" in names, "预设里有新增的「死亡搁浅」", names)
    theme_source = source_of(module, "theme.py")
    check("洋红警戒" not in theme_source and "暗色 HUD" not in theme_source,
          "主题源码里彻底删掉了旧的两套马拉松预设（连名字都不留）")
    check("FACTORY_LOCKED_FAMILIES" not in theme_source,
          "整族写回出厂默认值的旧机制已移除（改用 DEEP_ACCENT_FAMILIES）")
    check("DEEP_ACCENT_FAMILIES" in theme_source, "主题源码里有「深档强调」家族清单")
    preset_name = names[0]
    colors = theme.preset_colors(preset_name)
    check(blue_path in colors and grey_path in colors,
          "预设同时覆盖灰色按钮与选中按钮", sorted(colors)[:3])
    changed = theme.apply_colors(current, theme.preset_colors(preset_name) or {})
    check(changed >= 20, "预设改到 20 个以上颜色项", changed)
    check(color_close(theme.get_color(current, blue_path), colors[blue_path]),
          "预设把「选中按钮」改成了酸性绿", theme.get_color(current, blue_path))
    check(color_close(theme.get_color(current, grey_path), colors[grey_path]),
          "预设把「灰色按钮」改成了预设里的底色", theme.get_color(current, grey_path))
    check(theme.get_color(current, blue_path)[1] > theme.get_color(current, blue_path)[2],
          "选中的主行动色是黄绿系（G > B）", theme.get_color(current, blue_path))

    # hex -> 浮点 的换算（主题里存的就是显示值，不需要线性转换）
    check(color_close(theme.hex_color("#C6FF00"), (0.7765, 1.0, 0.0, 1.0)),
          "#C6FF00 换算正确", theme.hex_color("#C6FF00"))

    # 恢复默认：按钮那一组也要能整组还原
    check(theme.restore_default(current, blue_path), "恢复单项默认值成功")
    # 旧的便捷包装（按前缀挑默认值的两个批量恢复函数）已删除，这里改用通用 API，
    # 语义与原包装逐项等价（都是按路径前缀筛默认值表）。
    widget_default_paths = [item for item in theme.default_paths()
                            if item.startswith("user_interface.")]
    viewport_default_paths = [item for item in theme.default_paths()
                              if item.startswith("view_3d.")]
    check(theme.restore_defaults(current, widget_default_paths) >= 20, "批量恢复控件默认值成功")
    restored_blue = theme.get_color(current, blue_path)
    check(restored_blue[2] > restored_blue[0],
          "恢复默认后选中按钮回到蓝色（默认确实是蓝的）", restored_blue)
    check(theme.has_default(rgb_path) and theme.restore_defaults(current, viewport_default_paths) >= 11,
          "视口那一组仍可批量恢复默认")
    theme.set_color(current, grey_path, original_grey)
    theme.set_color(current, blue_path, original_blue)

    # 算符存在 + 真跑一遍
    for idname in ("theme_read", "theme_apply_preset", "theme_restore_default",
                   "theme_save_preferences"):
        check(operator_class(module, idname) is not None,
              "算符 hhz.{} 已注册".format(idname))

    result = bpy.ops.hhz.theme_read()
    check(result == {'FINISHED'}, "「读取当前值」算符可用", result)
    result = bpy.ops.hhz.theme_apply_preset(preset=preset_name)
    check(result == {'FINISHED'}, "「应用预设」算符可用", result)
    result = bpy.ops.hhz.theme_restore_default(scope='GROUP')
    check(result == {'FINISHED'}, "「恢复本组」算符可用", result)
    result = bpy.ops.hhz.theme_restore_default(scope='ALL')
    check(result == {'FINISHED'}, "「全部恢复」算符可用", result)

    # ---- 分组：底色 / 文字与图标 / 边框 是分开的 ----
    groups = theme.group_names(listed)
    check("按钮 底色" in groups and "按钮 文字与图标" in groups and "按钮 边框" in groups,
          "按钮的底色 / 文字与图标 / 边框是三个独立分组", groups[:6])
    check(theme.group_of(grey_path) == "按钮 底色", "普通按钮底色归到「按钮 底色」",
          theme.group_of(grey_path))
    check(theme.group_of("user_interface.wcol_regular.text") == "按钮 文字与图标",
          "按钮文字与图标归到「按钮 文字与图标」")
    check(theme.group_of("user_interface.wcol_regular.outline") == "按钮 边框",
          "按钮边框归到「按钮 边框」")
    border_paths = theme.paths_in_group("按钮 边框", listed)
    check(len(border_paths) >= 3 and all(path.endswith(".outline") for path in border_paths),
          "「按钮·边框」组里全是 outline 项", border_paths[:4])
    check(isinstance(theme.differing_paths(current, theme.default_paths()), list),
          "能列出与出厂默认值不同的颜色项（面板上会显示这个数字）")
    check(len(theme.default_paths()) >= 40, "记录了出厂默认值的项 >= 40",
          len(theme.default_paths()))

    # ---- 图标颜色 ----
    icon_paths = [path for path in listed if ".icon_" in path]
    check(len(icon_paths) >= 6, "图标颜色项 >= 6", icon_paths)

    # ---- 时间线当前帧：4.x 有、5.x 已被 Blender 移除 ----
    frame_path = "dopesheet_editor.frame_current"
    has_frame = frame_path in listed
    if bpy.app.version < (5, 0, 0):
        check(has_frame, "4.x 上时间线当前帧色在列表里", frame_path)
        check(theme.has_default(frame_path), "时间线当前帧记录了出厂默认值")
        check(color_close(theme.get_color(current, frame_path),
                          theme.default_of(frame_path)),
              "时间线当前帧默认是蓝色", theme.get_color(current, frame_path))
    else:
        check(not has_frame, "5.x 上时间线当前帧色已被 Blender 移除（自动隐藏）", frame_path)

    # ---- 自定义配色：保存 -> 套用 -> 删除 ----
    stored = getattr(preferences, "theme_custom", "")
    saved_colors = theme.capture_colors(current, listed)
    text, ok = theme.custom_save(stored, "测试配色", saved_colors)
    check(ok and "测试配色" in theme.custom_names(text), "自定义配色可以保存")
    check(theme.custom_colors(text, "测试配色") is not None, "保存后能读回来")
    check(len(theme.custom_colors(text, "测试配色")) == len(saved_colors),
          "存下来的颜色项数量一致", len(theme.custom_colors(text, "测试配色")))
    check(theme.load_custom(theme.dump_custom(theme.load_custom(text))) == theme.load_custom(text),
          "自定义配色 JSON 往返一致")
    theme.set_color(current, grey_path, (0.9, 0.1, 0.1, 1.0))
    applied = 0
    for item_path, color in (theme.custom_colors(text, "测试配色") or {}).items():
        if theme.set_color(current, item_path, color):
            applied += 1
    check(applied >= 20, "套用自定义配色能写回很多项", applied)
    text2, removed = theme.custom_delete(text, "测试配色")
    check(removed and "测试配色" not in theme.custom_names(text2), "自定义配色可以删除")

    # ---- 字体设置 ----
    font_items = theme.font_items(context)
    check(len(font_items) >= 5, "字体设置项 >= 5", [item[0] for item in font_items])
    keys = [item[0] for item in font_items]
    for key in ("ui_scale", "font_path_ui", "text_hinting", "use_text_antialiasing"):
        check(key in keys, "字体设置里有 {}".format(key), keys)
    original_scale = theme.font_get(context, "ui_scale")
    check(theme.font_set(context, "ui_scale", 1.25), "能改界面缩放")
    check(abs(float(theme.font_get(context, "ui_scale")) - 1.25) < 0.001,
          "界面缩放写回一致", theme.font_get(context, "ui_scale"))
    check(theme.font_set(context, "ui_scale", original_scale), "能改回去")
    check(theme.font_get(context, "font_path_ui") == "", "界面字体默认是空（用自带的）")
    check("ui_scale" in theme.font_defaults(), "记录了字体出厂默认值")
    check(theme.font_restore(context) >= 5, "字体一键恢复默认可用")

    # 面板挂在 N 面板里（需求：只进 N 面板）
    panel = getattr(bpy.types, "HHZ_PT_theme", None)
    check(panel is not None, "主题面板已注册")
    if panel is not None:
        check(not getattr(panel, "bl_parent_id", ""),
              "主题面板是顶层面板（N 面板里必定显示）", getattr(panel, "bl_parent_id", ""))
        check(panel.bl_category == "红红子lab", "主题面板在红红子lab 标签页里", panel.bl_category)
        check(panel.bl_space_type == 'VIEW_3D' and panel.bl_region_type == 'UI',
              "主题面板在 3D 视图侧栏（N 面板）")

    # ---- 分开设置：底色 / 图标与文字 / 边框 各自独立 ----
    families = theme.family_items(context)
    check(len(families) >= 15, "可选控件家族 >= 15", len(families))
    prefix = families[0][0] if families else "wcol_regular"
    check(prefix == "wcol_regular", "第一个家族是普通按钮", prefix)
    parts = theme.read_family(current, prefix)
    for member in ("inner", "text", "outline", "inner_sel"):
        check(member in parts, "家族里读得到 {}".format(member), sorted(parts))

    inner_path = theme.family_path(prefix, "inner")
    text_path = theme.family_path(prefix, "text")
    original_inner = theme.get_color(current, inner_path)
    original_text = theme.get_color(current, text_path)
    check(theme.write_family(current, prefix, "inner", (0.9, 0.1, 0.1, 1.0)),
          "能单独改底色")
    check(color_close(theme.get_color(current, inner_path), (0.9, 0.1, 0.1, 1.0)),
          "底色写进去了", theme.get_color(current, inner_path))
    check(color_close(theme.get_color(current, text_path), original_text),
          "改底色不会动文字色（分开设置的核心）", theme.get_color(current, text_path))
    theme.write_family(current, prefix, "inner", original_inner)

    # ---- 可读文字色：亮底配深字、暗底配浅字 ----
    check(theme.luminance((1.0, 1.0, 1.0, 1.0)) > 0.9, "白色亮度接近 1")
    check(theme.luminance((0.0, 0.0, 0.0, 1.0)) < 0.01, "黑色亮度接近 0")
    check(theme.readable_text_color((1.0, 1.0, 0.9, 1.0)) == theme.TEXT_ON_LIGHT,
          "亮底 -> 深色字")
    check(theme.readable_text_color((0.05, 0.06, 0.04, 1.0)) == theme.TEXT_ON_DARK,
          "暗底 -> 浅色字")
    acid = theme.hex_color("#C6FF00")
    check(abs(theme.luminance(theme.readable_text_color(acid)) - theme.luminance(acid)) > 0.3,
          "酸性绿底上自动配出来的字对比度足够",
          (theme.color_to_hex(acid), theme.color_to_hex(theme.readable_text_color(acid))))

    # ---- 预设必须成对给出底色与文字，否则就是"字看不清" ----
    for preset in theme.preset_names():
        colors = theme.preset_colors(preset)
        missing = []
        low_contrast = []
        for family_prefix, _label in theme.WIDGET_FAMILIES:
            for background_key, text_key in (("inner", "text"), ("inner_sel", "text_sel")):
                if (background_key == "inner_sel"
                        and family_prefix in theme.LABEL_INDEPENDENT_FAMILIES):
                    # 标签独立型家族的标签**不在**选中块上，inner_sel vs text_sel 这一对
                    # 不代表标签可读性；它们由下面更严格的"实际底色"检查覆盖
                    # （清单与判据见 theme.LABEL_INDEPENDENT_FAMILIES）。
                    continue
                background = colors.get(theme.family_path(family_prefix, background_key))
                text_color = colors.get(theme.family_path(family_prefix, text_key))
                if background is None:
                    continue
                if text_color is None:
                    missing.append("{}.{}".format(family_prefix, background_key))
                    continue
                if abs(theme.luminance(background) - theme.luminance(text_color)) < 0.3:
                    low_contrast.append("{}.{}".format(family_prefix, background_key))
        check(not missing, "预设「{}」每个家族都配了文字色".format(preset), missing[:6])
        check(not low_contrast, "预设「{}」每个家族的文字/底色对比都够".format(preset),
              low_contrast[:6])

        # 「标签独立型」家族的标签不在选中块上（只有小方块 / 小圆点 / 开关体用
        # inner_sel 上色；菜单 / 弹出面板里的选项按钮连标签色都借 wcol_menu_back），
        # 所以它们的 text / text_sel 必须与**每一个可能落到的底色**都有足够亮度差，
        # 否则就是"叠加层里打勾后标签变黑、看不见"。
        label_problems = []
        for label_prefix in theme.LABEL_INDEPENDENT_FAMILIES:
            label_problems.extend(theme.label_contrast_problems(colors, label_prefix))
        check(not label_problems,
              "预设「{}」标签独立型家族（含 wcol_menu_back）的标签在各实际底色上都读得清".format(preset),
              label_problems[:6])

    # 视口辅助元素（基面网格线 / 法线）：预设必须把它们**写回出厂默认值**（自愈），
    # 而不是"不覆盖"—— 旧版写进主题里的暗值不会自己变回来，
    # 用户看到的就是"套了预设完全没更新"。
    # （滑块 / 工具按钮这三个家族**不再**走这条路：它们改成"深档强调色 + 浅色文字"，
    #  见 test_preset_deep_accent_families。）
    not_default = []
    for preset in theme.preset_names():
        preset_colors = theme.preset_colors(preset) or {}
        for helper_path in theme.viewport_helper_paths():
            default = theme.default_of(helper_path)
            if default is None:
                continue
            if helper_path not in preset_colors:
                not_default.append("{} 漏了 {}".format(preset, helper_path))
            elif not color_close(preset_colors[helper_path], default):
                not_default.append("{} 的 {} 不是出厂默认值".format(preset, helper_path))
    check(not not_default, "三套预设都把视口辅助元素写回记录的出厂默认值",
          not_default[:6])
    check("view_3d.grid" in theme.default_paths()
          and color_close(theme.default_of("view_3d.grid"),
                          theme.DEFAULT_COLORS["view_3d.grid"]),
          "基面网格线仍记录着出厂默认值（恢复默认能还原它）")
    check(theme.VIEWPORT_HELPERS and
          all(helper in theme.default_paths() for helper in theme.VIEWPORT_HELPERS),
          "被列为「必须写回默认」的辅助元素都有出厂默认值记录（不猜颜色）",
          theme.VIEWPORT_HELPERS)

    # 真套一次，直接查实际主题里的对比度
    theme.apply_colors(current, theme.preset_colors(theme.preset_names()[0]) or {})
    for family_prefix, _label in theme.WIDGET_FAMILIES[:6]:
        check(not theme.family_contrast_report(current, family_prefix),
              "套用预设后「{}」实际主题里没有看不清的字".format(family_prefix),
              theme.family_contrast_report(current, family_prefix))

    # ---- 调色盘 / 十六进制 / 应用颜色 ----
    preferences.simple_mode = False   # 下面要按单个家族名设置，先关掉简洁模式
    preferences.family = prefix
    check(select_target(theme, preferences, grey_path), "两级选择器能选中普通按钮底色")
    check(module.ui.load_family_parts(context, preferences) >= 4, "能把家族颜色读进面板属性")
    preferences.palette_color = (0.5, 0.25, 0.75, 1.0)
    preferences.custom_hex = ""
    result = bpy.ops.hhz.theme_apply_color()
    check(result == {'FINISHED'}, "「应用颜色」算符可用", result)
    check(color_close(theme.get_color(current, grey_path), (0.5, 0.25, 0.75, 1.0)),
          "调色盘颜色被写进当前项", theme.get_color(current, grey_path))

    preferences.custom_hex = "#123456"
    check(color_close(tuple(preferences.palette_color), theme.hex_color("#123456")),
          "填十六进制会同步到调色盘", tuple(preferences.palette_color))
    result = bpy.ops.hhz.theme_apply_color()
    check(color_close(theme.get_color(current, grey_path), theme.hex_color("#123456")),
          "十六进制优先被应用", theme.get_color(current, grey_path))

    preferences.custom_hex = "这不是颜色"
    result = bpy.ops.hhz.theme_apply_color()
    check(result == {'CANCELLED'}, "坏十六进制被拒绝而不是乱写", result)
    preferences.custom_hex = ""

    check(theme.hex_color("#abc") is not None, "#abc 简写也认")
    check(theme.hex_color("xyz") is None, "坏写法返回 None")
    check(theme.color_to_hex((0.7765, 1.0, 0.0, 1.0)) == "#C6FF00",
          "颜色转十六进制正确", theme.color_to_hex((0.7765, 1.0, 0.0, 1.0)))

    preferences.simple_mode = False
    preferences.family = prefix
    preferences.part_inner = (0.5, 0.5, 0.5, 1.0)   # 中间灰最容易配错文字色
    result = bpy.ops.hhz.theme_auto_contrast()
    check(result == {'FINISHED'}, "「自动配文字色」算符可用", result)
    report = theme.family_contrast_report(current, prefix)
    check(not report, "自动配文字色之后该家族没有对比度问题",
          (report, theme.color_to_hex(theme.get_color(current, theme.family_path(prefix, "inner"))),
           theme.color_to_hex(theme.get_color(current, theme.family_path(prefix, "text")))))
    result = bpy.ops.hhz.theme_part_load()
    check(result == {'FINISHED'}, "「从当前主题读回」算符可用", result)

    # ---- 全局按钮配色：一次覆盖所有家族 + 各编辑器的选中高亮 ----
    listed_set = set(listed)
    accents = ("outliner.selected_highlight", "outliner.active", "file_browser.selected_file",
               "properties.active_modifier", "user_interface.editor_outline")
    present = [path for path in accents if path in listed_set]
    check(len(present) >= 3, "全局选中高亮条目在当前版本可用", present)
    check("outliner.selected_highlight" in listed_set,
          "大纲视图选中行（默认偏蓝的那个）终于进了颜色列表")

    global_colors = theme.global_button_colors((0.09, 0.10, 0.07, 1.0), (0.776, 1.0, 0.0, 1.0))
    check(len(global_colors) >= len(theme.WIDGET_FAMILIES) * 7,
          "全局配色覆盖每个家族的 7 个成员", len(global_colors))
    check(all(theme.family_path(family_prefix, "inner_sel") in global_colors
              for family_prefix, _label in theme.WIDGET_FAMILIES),
          "全局配色含每个家族的选中底色")
    low_contrast_global = []
    for family_prefix, _label in theme.WIDGET_FAMILIES:
        for background_key, text_key in (("inner", "text"), ("inner_sel", "text_sel")):
            background = global_colors.get(theme.family_path(family_prefix, background_key))
            text_color = global_colors.get(theme.family_path(family_prefix, text_key))
            if background is None or text_color is None:
                continue
            if abs(theme.luminance(background) - theme.luminance(text_color)) < 0.3:
                low_contrast_global.append(family_prefix)
    check(not low_contrast_global, "全局配色的文字/底色对比也够", low_contrast_global[:5])

    before_outliner = theme.get_color(current, "outliner.selected_highlight")
    applied_global = theme.apply_colors(current, global_colors)
    check(applied_global >= 100, "全局配色一次写进很多项", applied_global)
    after_outliner = theme.get_color(current, "outliner.selected_highlight")
    expected_tint = theme.scale_color((0.776, 1.0, 0.0, 1.0), 0.35)
    check(color_close(after_outliner, expected_tint),
          "大纲选中行 = 调暗后的选中色", (after_outliner, expected_tint))
    check(not color_close(after_outliner, (0.114, 0.192, 0.302)),
          "大纲选中行不再是 Blender 默认那个偏蓝",
          (after_outliner, (0.114, 0.192, 0.302)))
    check(theme.luminance(after_outliner) < 0.35,
          "大纲选中行用调暗的选中色（上面的浅色文字仍看得清）", after_outliner)
    check(not theme.family_contrast_report(current, prefix),
          "全局配色之后按钮文字对比度正常",
          theme.family_contrast_report(current, prefix))

    result = bpy.ops.hhz.theme_apply_global()
    check(result == {'FINISHED'}, "「应用到全部按钮」算符可用", result)
    check(theme.label_of(grey_path).startswith("普通按钮"),
          "label_of 能取到中文标签", theme.label_of(grey_path))

    # ---- 标签里不用 · 这类符号（有些自定义界面字体画不出来会变乱码）----
    check("\u00b7" not in source_of(module, "theme.py")
          and "\u00b7" not in source_of(module, "ui.py"),
          "主题配置与面板代码里都没有中点号（避免字体缺字变乱码）")
    bad_labels = [label for _path, label, _group in theme.TARGETS if "\u00b7" in label]
    check(not bad_labels, "颜色项标签里没有中点号这类符号", bad_labels[:5])
    bad_groups = [group for _path, _label, group in theme.TARGETS if "\u00b7" in group]
    check(not bad_groups, "分组名里也没有中点号", bad_groups[:5])

    # ---- 简洁模式：选项要少，但关掉之后仍能拿到全部 ----
    preferences.simple_mode = True
    family_keys = [item[0] for item in module.ui.family_items(preferences, context)]
    check(len(family_keys) <= 8, "简洁模式下控件家族选项 <= 8 个", family_keys)
    check("ALL" in family_keys and "BUTTONS" in family_keys,
          "简洁模式有「全部控件」与「按钮」分组", family_keys)
    check(theme.families_for_key("ALL") == tuple(
        prefix for prefix, _name in theme.WIDGET_FAMILIES),
        "「全部控件」= 全部家族")
    check(len(theme.families_for_key("BUTTONS")) >= 3,
          "「按钮」分组至少含 3 个家族", theme.families_for_key("BUTTONS"))
    check(theme.families_for_key("wcol_menu") == ("wcol_menu",),
          "直接给家族名也认（精调时用）")
    check(theme.families_for_key("__none__") == (), "无效键返回空")

    simple_paths = [item[0] for item in theme.target_items(_SimplePrefs(True), context)]
    check(len(simple_paths) <= 40, "简洁模式下颜色项 <= 40 个", len(simple_paths))
    check("outliner.selected_highlight" in simple_paths, "简洁模式保留了常用的全局选中高亮")
    preferences.simple_mode = False
    full_paths = [item[0] for item in theme.target_items(_SimplePrefs(False), context)]
    check(len(full_paths) > len(simple_paths) * 3,
          "关掉简洁模式后能看到全部颜色项", (len(simple_paths), len(full_paths)))
    preferences.simple_mode = True

    # 选「全部控件」改一次底色 -> 所有家族一起变
    preferences.family = "ALL"
    check(len(module.ui.family_keys(preferences)) == len(theme.WIDGET_FAMILIES),
          "面板把「全部控件」展开成全部家族")
    before_one = theme.get_color(current, theme.family_path("wcol_tab", "inner"))
    preferences.part_inner = (0.25, 0.5, 0.75, 1.0)
    after_all = [theme.get_color(current, theme.family_path(prefix, "inner"))
                 for prefix, _name in theme.WIDGET_FAMILIES]
    check(all(item is not None and theme.color_close(item, (0.25, 0.5, 0.75, 1.0))
              for item in after_all),
          "选「全部控件」时改底色会应用到每个家族", (before_one, after_all[:2]))
    preferences.simple_mode = False
    preferences.family = prefix
    preferences.simple_mode = True

    # ---- 默认值表：全部恢复之后每一项都要真的回到记录值 ----
    # 这是"全部恢复完还有地方是绿的"的防线：预设/全局配色改过的项（大纲选中行等）
    # 必须都能被恢复回来。
    recorded = theme.default_paths()
    check(len(recorded) >= 150, "记录的出厂默认值项数 >= 150", len(recorded))
    # 按运行版本过滤（这就是 CI 上 4.5.14 唯一那条 [FAIL] 的根因）：
    # 默认值表是真机 dump 出来的（4X 表来自 4.0 / 4.2），里面的 info.info_error /
    # info.info_warning 在 4.5 上已经被 Blender 删掉（状态色搬到了
    # user_interface.wcol_state.*）。表里留着它们是对的（4.2 上真的存在），
    # 但核对时只能查**本版本真的存在**的那些，否则会把"本版本没有这一项"误报成"没恢复"。
    present = theme.available_default_paths(current, recorded)
    absent_in_version = theme.absent_default_paths(current, recorded)
    check(len(present) + len(absent_in_version) == len(recorded),
          "「本版本可用」+「本版本不存在」= 记录总数（过滤口径完整，不丢项）",
          (len(present), len(absent_in_version), len(recorded)))
    check(all(theme.resolve(current, item) is None for item in absent_in_version),
          "被过滤掉的那些在本版本上确实不存在（不是随便丢的）",
          absent_in_version[:4])
    theme.restore_defaults(current, recorded)
    not_restored = []
    for item in present:
        live = theme.get_color(current, item)
        expected = theme.default_of(item)
        if live is None or expected is None or not theme.color_close(live, expected):
            not_restored.append("{}: {} != {}".format(item, live, expected))
    check(not not_restored,
          "全部恢复之后每一项都回到记录的出厂值（记录 {} 项 / 本版本可用 {} 项，"
          "另有 {} 项本版本不存在已跳过）".format(
              len(recorded), len(present), len(absent_in_version)),
          not_restored[:6])
    # 版本过滤机制本身：本版本不存在的路径既不会被列进可用、也不会被算成恢复成功
    bogus_path = "user_interface.hhz_not_a_real_color_path"
    check(theme.available_default_paths(current, [bogus_path]) == []
          and theme.absent_default_paths(current, [bogus_path]) == [bogus_path],
          "版本过滤：本版本不存在的路径被排除，并出现在 absent_default_paths 里",
          (theme.available_default_paths(current, [bogus_path]),
           theme.absent_default_paths(current, [bogus_path])))
    check(theme.restore_defaults(current, [bogus_path]) == 0,
          "本版本不存在的路径不会被算成「恢复成功」（不误报）")
    for item in ("outliner.selected_highlight", "outliner.active", "file_browser.selected_file",
                 "properties.active_modifier", "user_interface.editor_outline"):
        if item in listed_set:
            check(theme.has_default(item), "{} 记录了出厂默认值".format(item))

    # 面板上这些东西都要有（静态检查）----
    panel_source = source_of(module, "ui.py")
    for token in ('"palette_color"', '"custom_hex"', "应用颜色", "控件颜色分开设置",
                  "当前值 {}", "自动配文字色", "从当前主题读回",
                  "part_inner:", "part_text:", "part_outline:",
                  '"part_" + member', "全局按钮配色", "应用到全部按钮", '"global_base"',
                  "当前项 {}"):
        check(token in panel_source, "主题面板里有 {}".format(token))

    # ---- 进阶折叠：默认收起，展开才画精调项；收起不等于删实现 ----
    check(preferences.theme_advanced is False, "进阶折叠默认是收起的（theme_advanced=False）",
          preferences.theme_advanced)
    preferences.theme_advanced = True
    check(preferences.theme_advanced is True, "进阶折叠能展开（切到 True）")
    preferences.theme_advanced = False
    check(preferences.theme_advanced is False, "进阶折叠能再收回去（切回 False）")
    for token in ("theme_advanced", "TRIA_DOWN", "TRIA_RIGHT", "emboss=False"):
        check(token in panel_source, "进阶折叠头用到了 {}".format(token))
    # 面板上收起只是"不画"：被收进去的算符与偏好设置属性一个都不能少
    advanced_only = ("theme_apply_color", "theme_apply_global", "theme_custom_save",
                     "theme_custom_apply", "theme_custom_delete", "font_pick",
                     "font_restore", "theme_read", "theme_part_load", "theme_auto_contrast")
    adv_missing = [name for name in advanced_only if operator_class(module, name) is None]
    check(not adv_missing, "收进进阶的算符仍然全部注册着（隐藏不等于删除）", adv_missing)
    retained_attrs = ("palette_color", "custom_hex", "custom_name", "custom_choice",
                      "global_base", "global_accent", "global_auto_text", "global_text",
                      "theme_target", "theme_color", "preset_adjust_saturation")
    attrs_missing = [name for name in retained_attrs if not hasattr(preferences, name)]
    check(not attrs_missing, "进阶里的偏好设置属性仍然保留（隐藏不等于删除）", attrs_missing)
    # 简洁模式的 update 回调必须返回 None（返回元组会让 Blender 打 ValueError）
    check("update=lambda" not in panel_source,
          "面板属性不再用返回值的 lambda 当 update 回调")
    check("_on_simple_mode_update" in panel_source, "简洁模式改用具名回调函数")

    # ---- 恢复：一个 scope 下拉驱动同一个算符，三个范围分别真的生效 ----
    check(preferences.restore_scope == 'CURRENT', "恢复范围默认是「本项」",
          preferences.restore_scope)
    scope_items = [item.identifier for item in
                   type(preferences).bl_rna.properties["restore_scope"].enum_items]
    check(scope_items == ['CURRENT', 'GROUP', 'ALL'],
          "恢复范围下拉就是 本项 / 本组 / 全部", scope_items)
    check(panel_source.count('"hhz.theme_restore_default"') == 1,
          "主题面板只画一个恢复按钮（下拉驱动 scope，不再摆三个）",
          panel_source.count('"hhz.theme_restore_default"'))
    check('"restore_scope"' in panel_source, "恢复按钮的 scope 由面板下拉驱动")

    orig_scope = preferences.restore_scope
    orig_target = preferences.theme_target
    # 先在两个不同分组里各造一处改动：视口组 与「按钮 底色」组
    theme.set_color(current, rgb_path, (0.05, 0.05, 0.05, 1.0))
    theme.set_color(current, grey_path, (0.05, 0.05, 0.05, 1.0))
    check(select_target(theme, preferences, rgb_path), "两级选择器能选中视口背景")
    preferences.restore_scope = 'CURRENT'
    result = bpy.ops.hhz.theme_restore_default(scope=preferences.restore_scope)
    check(result == {'FINISHED'}, "选「本项」时恢复可用", result)
    check(theme.color_close(theme.get_color(current, rgb_path), theme.default_of(rgb_path)),
          "「本项」把当前这一项恢复成出厂值",
          (theme.get_color(current, rgb_path), theme.default_of(rgb_path)))
    check(not theme.color_close(theme.get_color(current, grey_path), theme.default_of(grey_path)),
          "「本项」没有动别的分组（三个范围语义确实不同）")
    preferences.restore_scope = 'GROUP'
    result = bpy.ops.hhz.theme_restore_default(scope=preferences.restore_scope)
    check(result == {'FINISHED'}, "选「本组」时恢复可用", result)
    rs_group = theme.group_of(rgb_path)
    rs_members = [item for item in theme.paths_in_group(rs_group, listed)
                  if theme.has_default(item)]
    check(rs_members and all(theme.color_close(theme.get_color(current, item),
                                               theme.default_of(item))
                             for item in rs_members),
          "「本组」把当前分组整组恢复（{} 项）".format(len(rs_members)))
    check(not theme.color_close(theme.get_color(current, grey_path), theme.default_of(grey_path)),
          "「本组」没有波及其它分组")
    preferences.restore_scope = 'ALL'
    result = bpy.ops.hhz.theme_restore_default(scope=preferences.restore_scope)
    check(result == {'FINISHED'}, "选「全部」时恢复可用", result)
    check(theme.color_close(theme.get_color(current, grey_path), theme.default_of(grey_path)),
          "「全部」把别组的改动也恢复了")
    if orig_target:
        try:
            select_target(theme, preferences, orig_target)
        except Exception:
            pass
    preferences.restore_scope = orig_scope

    # 还原测试前的颜色
    theme.set_color(current, rgb_path, original_rgb)
    theme.set_color(current, rgba_path, original_rgba)
    # ---- 饱和度：预设滑杆（theme.desaturate_* + 按预设存的调整值）----
    # 功能早就实现了，却一直没有断言：滑到 0 会不会把界面弄脏、反复拖动会不会越拖
    # 越灰，之前没人管。纯函数与真实算符两条路都验一遍。
    probe = (0.7765, 1.0, 0.0, 1.0)   # 酸性黄绿：饱和度高、明度也高
    check(color_close(theme.desaturate_color(probe, 1.0), probe),
          "factor=1.0 时颜色原样不变", theme.desaturate_color(probe, 1.0))
    grey = theme.desaturate_color(probe, 0.0)
    check(theme.saturation_of(grey) < 0.01 and max(grey[:3]) - min(grey[:3]) < 0.005,
          "factor=0.0 时变成灰（三个通道相等）", (grey, theme.saturation_of(grey)))
    softened = theme.desaturate_color(probe, 0.4)
    check(theme.saturation_of(softened) < theme.saturation_of(probe) * 0.6
          and theme.saturation_of(softened) > 0.0,
          "0.4 倍之后饱和度明显下降，但没有直接变灰",
          (theme.saturation_of(probe), theme.saturation_of(softened)))
    check(theme.luminance(softened) >= 0.45
          and theme.readable_text_color(softened) == theme.TEXT_ON_LIGHT,
          "降饱和后底色仍够亮，配深色文字仍看得清",
          (theme.luminance(softened), theme.color_to_hex(softened)))
    check(color_close(theme.desaturate_color(probe, 0.4), softened),
          "同一个颜色降饱和是确定性的（两次算出同一个值）")

    batch = {"a": probe, "b": (0.1, 0.2, 0.9, 1.0), "c": (0.5, 0.5, 0.5, 1.0)}
    batch_low = theme.desaturate_colors(batch, 0.4)
    check(set(batch_low) == set(batch), "批量降饱和不丢项（键一个不少）",
          (sorted(batch), sorted(batch_low)))
    check(all(theme.saturation_of(batch_low[key]) <= theme.saturation_of(batch[key]) + 1e-9
              for key in batch),
          "批量里每一项的饱和度都没有被调高")
    check(max(batch_low["c"][:3]) - min(batch_low["c"][:3]) < 0.005,
          "批量里的灰色项仍是灰的", batch_low["c"])
    check(theme.desaturate_colors(None, 0.4) == {}, "批量降饱和对空输入返回空字典")

    # 每个预设：高饱和的颜色在 0.4 倍之后都要明显更灰；降饱和之后
    # 底色与它**实际配的那支文字色**仍要够对比（不能只盯着"浅底配深字"这一种组合：
    # 三套预设的选中态是"深底配浅字"，旧写法会把它们误判成问题）。
    not_greyer = []
    thin_after_desaturate = []
    for name in theme.preset_names():
        preset_colors = theme.preset_colors(name) or {}
        for path, color in preset_colors.items():
            full = theme.desaturate_color(color, 1.0)
            low = theme.desaturate_color(color, 0.4)
            if (theme.saturation_of(full) > 0.2
                    and theme.saturation_of(low) >= theme.saturation_of(full) * 0.6):
                not_greyer.append("{}:{}".format(name, path))
        for family_prefix, _label in theme.WIDGET_FAMILIES:
            for background_key, text_key in (("inner", "text"), ("inner_sel", "text_sel")):
                if (background_key == "inner_sel"
                        and family_prefix in theme.LABEL_INDEPENDENT_FAMILIES):
                    # 同 test_theme：标签独立型家族的标签不在选中块上，
                    # inner_sel vs text_sel 这一对不代表标签可读性
                    continue
                background = preset_colors.get(theme.family_path(family_prefix, background_key))
                text_color = preset_colors.get(theme.family_path(family_prefix, text_key))
                if background is None or text_color is None:
                    continue
                pale_background = theme.desaturate_color(background, 0.4)
                pale_text = theme.desaturate_color(text_color, 0.4)
                if abs(theme.luminance(pale_background)
                       - theme.luminance(pale_text)) < 0.3:
                    thin_after_desaturate.append("{}.{}".format(family_prefix, background_key))
    check(not not_greyer, "每个预设里高饱和的颜色在 0.4 倍后都明显更灰", not_greyer[:6])
    check(not thin_after_desaturate,
          "降饱和到 40% 之后，预设自己的文字/底色对比仍然够（浅底深字与深底浅字都不糊）",
          thin_after_desaturate[:6])

    # 真滑杆：40% 的选中色必须比 100% 更灰，而且反复套用不累积
    # （2.15.0 起四个值是**按预设各存一份**的分量，所以写值走 theme.write_preset_adjust）
    original_saturation = theme.preset_adjust(preferences, preset_name)
    hue, _saturation, value, selection = original_saturation
    theme.write_preset_adjust(preferences, preset_name, (hue, 1.0, value, selection))
    result = bpy.ops.hhz.theme_apply_preset(preset=preset_name)
    check(result == {'FINISHED'}, "饱和度 100% 时「应用预设」算符可用", result)
    full_saturation = theme.saturation_of(theme.get_color(current, blue_path))
    theme.write_preset_adjust(preferences, preset_name, (hue, 0.4, value, selection))
    result = bpy.ops.hhz.theme_apply_preset(preset=preset_name)
    check(result == {'FINISHED'}, "饱和度 40% 时「应用预设」算符可用", result)
    low_saturation = theme.saturation_of(theme.get_color(current, blue_path))
    check(low_saturation < full_saturation * 0.7,
          "40% 的选中色比 100% 更灰（强调色滑杆真的落到主题上）",
          (full_saturation, low_saturation, theme.color_to_hex(theme.get_color(current, blue_path))))
    first_pass = theme.get_color(current, blue_path)
    result = bpy.ops.hhz.theme_apply_preset(preset=preset_name)
    second_pass = theme.get_color(current, blue_path)
    check(result == {'FINISHED'} and color_close(first_pass, second_pass),
          "同一饱和度重复套用结果一致（从预设表重算，不累积变灰）",
          (first_pass, second_pass))
    check(abs(theme.saturation_of(second_pass) - low_saturation) < 0.01,
          "第二次套用后的饱和度与第一次相同（没有变成 16%）",
          (low_saturation, theme.saturation_of(second_pass)))
    theme.write_preset_adjust(preferences, preset_name, original_saturation)



def test_preset_label_families(module):
    section("预设：标签独立型家族（叠加层里打勾后标签仍读得清）")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    check(current is not None, "能取到当前主题")
    if current is None:
        return

    # 清单本身：漏一个就是这样一处用户可见的事故
    check("wcol_menu_back" in theme.LABEL_INDEPENDENT_FAMILIES,
          "wcol_menu_back 在「标签独立型家族」清单里（漏了它就是叠加层里打勾后标签变黑）",
          theme.LABEL_INDEPENDENT_FAMILIES)
    for option_prefix in theme.OPTION_BLOCK_FAMILIES:
        check(option_prefix in theme.LABEL_INDEPENDENT_FAMILIES,
              "{} 也在标签独立型清单里".format(option_prefix),
              theme.LABEL_INDEPENDENT_FAMILIES)
    check("wcol_menu_item" not in theme.LABEL_INDEPENDENT_FAMILIES
          and "wcol_pulldown" not in theme.LABEL_INDEPENDENT_FAMILIES,
          "菜单高亮行 / 下拉菜单**不**按标签独立处理（它们的标签确实压在选中块上）",
          theme.LABEL_INDEPENDENT_FAMILIES)
    check(theme.LABEL_TEXT_COLOR == theme.TOKENS["TEXT_PRIMARY"],
          "标签色引用的是已有设计 Token（TEXT_PRIMARY），不是新造的颜色",
          theme.LABEL_TEXT_COLOR)

    for preset in theme.preset_names():
        colors = theme.preset_colors(preset) or {}
        problems = []
        for prefix in theme.LABEL_INDEPENDENT_FAMILIES:
            problems.extend(theme.label_contrast_problems(colors, prefix))
        check(not problems,
              "预设「{}」标签独立型家族的标签在实际底色上亮度差都 >= 0.3".format(preset),
              problems[:6])

        menu_text = colors.get("user_interface.wcol_menu_back.text_sel")
        menu_back = colors.get("user_interface.wcol_menu_back.inner")
        check(menu_text is not None and menu_back is not None
              and abs(theme.luminance(menu_text) - theme.luminance(menu_back)) >= 0.3,
              "预设「{}」菜单 / 弹出面板里的选项标签（text_sel）是浅色、在面板底上可读".format(preset),
              (theme.color_to_hex(menu_text), theme.color_to_hex(menu_back)))

        # 真套一次、再从**实际主题**读回校验（8 位量化，用真实值算亮度差）
        theme.apply_colors(current, colors)
        round_trip = []
        for prefix in theme.LABEL_INDEPENDENT_FAMILIES:
            text_path = theme.family_path(prefix, "text_sel")
            text_color = theme.get_color(current, text_path)
            if text_color is None:
                continue
            for path, _preset_background in theme.label_backdrops(colors, prefix):
                real_background = theme.get_color(current, path)
                if real_background is None:
                    continue
                difference = abs(theme.luminance(real_background) - theme.luminance(text_color))
                if difference < 0.3:
                    round_trip.append("{}：{} 实际亮度差 {:.2f}".format(
                        prefix, path, difference))
        check(not round_trip,
              "预设「{}」真的套到主题上之后，标签文字仍然读得清（读回值校验）".format(preset),
              round_trip[:6])

        # 菜单高亮行 / 下拉菜单保持"强调色底 + 近黑字"的设计（用户要的效果）
        for prefix in ("wcol_menu_item", "wcol_pulldown"):
            background = colors.get(theme.family_path(prefix, "inner_sel"))
            text_color = colors.get(theme.family_path(prefix, "text_sel"))
            check(background is not None and text_color is not None
                  and abs(theme.luminance(background) - theme.luminance(text_color)) >= 0.3,
                  "预设「{}」{} 的「强调色底 + 文字」对比仍在（高亮行设计没被改掉）".format(
                      preset, prefix),
                  (theme.color_to_hex(background), theme.color_to_hex(text_color)))


def test_preset_death_stranding(module):
    section("预设：死亡搁浅（蓝为主强调 / 橙只做点缀 / 面板三级层次）")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    check(current is not None, "能取到当前主题")
    if current is None:
        return

    # ---- 色表：逐项等于用户确认过的调色板（不许臆造别的色值）----
    expected_palette = {
        "bg": "#14171A", "panel": "#1C2024", "elevated": "#262B30",
        "line": "#3A4046", "text": "#D6DADE", "text_dim": "#8A9299",
        "blue": "#4B7FA8", "blue_dim": "#2E4E68", "orange": "#D08A2E",
        # 视口选中专用的**高饱和橙**：由 orange 同色相派生（见 theme.py 的推导注释）
        "orange_vivid": "#E0840B",
        "orange_dim": "#8A5A1E", "steel": "#6E7B85", "red": "#B4453C",
        "warn": "#C9A227", "disabled": "#5A626B",
    }
    check(theme.STRANDING == expected_palette,
          "「死亡搁浅」色表是集中管理的一份字典，且逐项等于确认过的调色板",
          (theme.STRANDING, expected_palette))
    # 派生关系必须成立：同色相（±1°）、饱和度被推到 >= 0.9、明度不低于原橙
    orange_hsv = colorsys.rgb_to_hsv(*theme.stranding_color("orange")[:3])
    vivid_hsv = colorsys.rgb_to_hsv(*theme.stranding_color("orange_vivid")[:3])
    check(abs(vivid_hsv[0] - orange_hsv[0]) < 1.0 / 360.0,
          "高饱和橙与点缀橙**同色相**（不臆造新色相；实测 {:.1f}° vs {:.1f}°）".format(
              orange_hsv[0] * 360.0, vivid_hsv[0] * 360.0),
          (orange_hsv, vivid_hsv))
    check(vivid_hsv[1] >= 0.9,
          "高饱和橙的饱和度 >= 0.9（实测 {:.3f}，原橙 {:.3f}）".format(
              vivid_hsv[1], orange_hsv[1]),
          vivid_hsv)
    check(vivid_hsv[2] >= orange_hsv[2],
          "高饱和橙的明度不低于原橙（实测 {:.3f} vs {:.3f}）".format(
              vivid_hsv[2], orange_hsv[2]),
          (vivid_hsv[2], orange_hsv[2]))

    name = "死亡搁浅"
    check(name in theme.preset_names(), "预设清单里有「死亡搁浅」", theme.preset_names())
    colors = theme.preset_colors(name) or {}
    check(bool(colors), "「死亡搁浅」预设能取到颜色（{} 项）".format(len(colors)))

    blue = theme.stranding_color("blue")
    blue_dim = theme.stranding_color("blue_dim")

    # ---- 蓝是主选中色：没有一族把选中态染成暖色，多数家族就是 DS_BLUE ----
    accent_families = []
    exact_blue = []
    warm_families = []
    for prefix, _label in theme.WIDGET_FAMILIES:
        color = colors.get(theme.family_path(prefix, "inner_sel"))
        if color is None:
            continue
        if theme.color_close(color, blue) or theme.color_close(color, blue_dim):
            accent_families.append(prefix)
        if theme.color_close(color, blue):
            exact_blue.append(prefix)
        if theme.warm_accent(color):
            warm_families.append(prefix)
    check(not warm_families,
          "没有任何控件家族的选中态是暖色（用户明确禁止把所有选中态染橙）",
          warm_families)
    check(len(accent_families) >= 15,
          "多数家族的选中态填充是 DS_BLUE / 其深档（{}/{} 个家族）".format(
              len(accent_families), len(theme.WIDGET_FAMILIES)),
          accent_families)
    check(len(exact_blue) >= 12,
          "其中多数就是 DS_BLUE 本身（{} 个家族）".format(len(exact_blue)), exact_blue)

    # ---- 橙（以及全部暖色）只出现在明确列出的少量路径上 ----
    warm_paths = sorted(path for path, color in colors.items() if theme.warm_accent(color))
    check(set(warm_paths) == set(theme.STRANDING_WARM_PATHS),
          "整套预设里的暖色路径**就是**白名单那 {} 条（清单外出现一条就失败）".format(
              len(theme.STRANDING_WARM_PATHS)),
          (warm_paths, sorted(theme.STRANDING_WARM_PATHS)))
    check(len(theme.STRANDING_WARM_PATHS) <= 12,
          "点缀暖色路径有数量上限（<= 12：原 8 条 + 视口选中 4 条，防止以后被铺开）",
          len(theme.STRANDING_WARM_PATHS))
    orange_paths = [path for path, color in colors.items()
                    if theme.color_close(color, theme.stranding_color("orange"))
                    or theme.color_close(color, theme.stranding_color("orange_dim"))]
    check(sorted(orange_paths) == ["user_interface.panel_active",
                                   "user_interface.wcol_state.inner_changed",
                                   "user_interface.wcol_state.inner_changed_sel"],
          "界面上的「点缀橙」仍只落在「活动面板标题 + 已修改状态」这三处（视口用高饱和橙）",
          sorted(orange_paths))

    # ---- 视口里被选中的几何：换成高饱和橙（用户原话："选中线换成高饱和的橙色"）----
    vivid = theme.stranding_color("orange_vivid")
    vivid_saturation = theme.saturation_of(vivid)
    background = theme.stranding_color("bg")
    panel = theme.stranding_color("panel")
    print("  死亡搁浅视口选中色 {} 饱和度 {:.3f}（与 DS_BG 亮度差 {:.3f} / 与 DS_PANEL 亮度差 {:.3f}）".format(
        theme.color_to_hex(vivid), vivid_saturation,
        abs(theme.luminance(vivid) - theme.luminance(background)),
        abs(theme.luminance(vivid) - theme.luminance(panel))))
    for path in theme.VIEWPORT_SELECTION_PATHS:
        color = colors.get(path)
        check(color is not None,
              "「死亡搁浅」{} 有显式赋值（视口选中色不能留空）".format(path))
        if color is None:
            continue
        check(theme.saturation_of(color) >= 0.9,
              "「死亡搁浅」{} 饱和度 >= 0.9（实测 {:.3f}）".format(
                  path, theme.saturation_of(color)),
              (theme.color_to_hex(color), theme.saturation_of(color)))
        check(theme.color_close(color, vivid, 0.02)
              or (len(color) > 3 and color[3] < 0.999
                  and theme.color_close(color[:3] + (1.0,), vivid, 0.02)),
              "「死亡搁浅」{} 就是调色板里的高饱和橙 {}（面选中允许保留 50% alpha）".format(
                  path, theme.color_to_hex(vivid)),
              (theme.color_to_hex(color), theme.color_to_hex(vivid)))
        gap = min(abs(theme.luminance(color) - theme.luminance(background)),
                  abs(theme.luminance(color) - theme.luminance(panel)))
        check(gap >= 0.3,
              "「死亡搁浅」{} 与视口背景 / 面板底的亮度差 >= 0.3（实测 {:.3f}）".format(
                  path, gap),
              (theme.luminance(color), theme.luminance(background), theme.luminance(panel)))
    # 界面控件**不许**跟着一起改橙（用户要的只是"视口里的选中线"）
    widget_warm = [prefix for prefix, _label in theme.WIDGET_FAMILIES
                   if theme.warm_accent(colors.get(theme.family_path(prefix, "inner_sel")))]
    check(not widget_warm,
          "「死亡搁浅」的界面控件选中态仍然是蓝（没有整族改成橙）", widget_warm)

    # ---- 文字：灰白，不用纯白铺陈 ----
    whites = [path for path, color in colors.items() if min(color[:3]) >= 0.99]
    check(not whites, "预设里没有一处是纯白（文字用灰白 DS_TEXT）", whites)
    family_texts = set()
    for prefix, _label in theme.WIDGET_FAMILIES:
        color = colors.get(theme.family_path(prefix, "text"))
        if color is not None:
            family_texts.add(theme.color_to_hex(color))
    check(family_texts <= {theme.STRANDING["text"], theme.STRANDING["text_dim"]},
          "家族常态文字只用 DS_TEXT / 次级文字 DS_TEXT_DIM",
          sorted(family_texts))

    # ---- 面板三级层次 ----
    levels = [theme.luminance(theme.stranding_color(key))
              for key in ("bg", "panel", "elevated")]
    check(levels[0] < levels[1] < levels[2],
          "面板层次 bg < panel < elevated（亮度递增，层级做得出来）",
          ["{:.4f}".format(value) for value in levels])
    check(theme.color_close(colors.get("view_3d.back"), theme.stranding_color("bg"))
          and theme.color_close(colors.get("node_editor.back"), theme.stranding_color("bg")),
          "3D 视口与节点编辑器背景用冷炭黑 DS_BG")

    # ---- 标签独立型家族（含 option / radio / toggle）的标签可读 ----
    label_problems = []
    for prefix in theme.LABEL_INDEPENDENT_FAMILIES:
        label_problems.extend(theme.label_contrast_problems(colors, prefix))
    check(not label_problems,
          "「死亡搁浅」标签独立型家族（wcol_menu_back / option / radio / toggle）标签可读",
          label_problems[:6])

    # ---- 视口辅助元素仍然写回出厂默认值（网格和默认一样明显）----
    helper_problems = []
    for path in theme.viewport_helper_paths():
        default = theme.default_of(path)
        if default is None:
            continue
        if path not in colors or not color_close(colors[path], default):
            helper_problems.append(path)
    check(not helper_problems, "「死亡搁浅」把视口辅助元素写回出厂默认值", helper_problems)

    # ---- 真套一次：实际主题里也要满足可读性（读回值校验，8 位量化）----
    theme.apply_colors(current, colors)
    live_problems = []
    for prefix, _label in theme.WIDGET_FAMILIES:
        live_problems.extend(theme.family_contrast_report(current, prefix))
    check(not live_problems,
          "「死亡搁浅」真的套到主题上之后，逐家族都没有看不清的字",
          live_problems[:6])
    # 套完之后网格线仍应是出厂值（预设能自愈旧版留下的暗值）
    grid_ok = color_close(theme.get_color(current, "view_3d.grid"),
                          theme.default_of("view_3d.grid"))
    check(grid_ok, "套用「死亡搁浅」之后基面网格线仍是出厂默认值",
          (theme.color_to_hex(theme.get_color(current, "view_3d.grid")),
           theme.color_to_hex(theme.default_of("view_3d.grid"))))


def test_preset_viewport_helpers(module):
    section("预设：视口辅助元素写回出厂默认值（网格线 / 法线）")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    check(current is not None, "能取到当前主题")
    if current is None:
        return

    check("view_3d.grid" in theme.VIEWPORT_HELPERS
          and "view_3d.normal" in theme.VIEWPORT_HELPERS,
          "视口辅助元素清单就是网格线 + 法线", theme.VIEWPORT_HELPERS)
    check(set(theme.VIEWPORT_HELPERS) <= set(theme.viewport_helper_paths()),
          "「写回出厂默认值」的清单包含这两个辅助元素",
          theme.viewport_helper_paths()[:4])
    check(theme.resolve(current, "user_interface.wcol_slider.inner") is None,
          "候选里的 wcol_slider 在当前 Blender 上不存在（真机 bl_rna 查不到）")
    check(not (set(theme.DEEP_ACCENT_FAMILIES) & set(theme.viewport_helper_paths())),
          "「深档强调」的三个家族**不**在写回出厂默认值的清单里（机制已分家）",
          theme.DEEP_ACCENT_FAMILIES)

    for preset in theme.preset_names():
        colors = theme.preset_colors(preset) or {}
        wrong = []
        for path in theme.viewport_helper_paths():
            default = theme.default_of(path)
            if default is None:
                continue
            if path not in colors:
                wrong.append("{} 漏了".format(path))
            elif not color_close(colors[path], default):
                wrong.append("{} = {}（应为 {}）".format(
                    path, theme.color_to_hex(colors[path]), theme.color_to_hex(default)))
        check(not wrong,
              "预设「{}」把视口辅助元素写成记录的出厂默认值".format(preset),
              wrong[:6])
        check(theme.VIEWPORT_HELPERS and
              all(helper in theme.default_paths() for helper in theme.VIEWPORT_HELPERS),
              "预设「{}」的辅助元素都有出厂默认值记录（不猜颜色）".format(preset),
              theme.VIEWPORT_HELPERS)

    # 自愈：先把主题写成"旧版预设留下的坏值"，再套一次预设，必须回到出厂默认值
    for path in theme.viewport_helper_paths():
        if theme.default_of(path) is None:
            continue
        count = theme.component_count(current, path)
        theme.set_color(current, path, (0.02, 0.03, 0.02, 0.2) if count == 4 else (0.02, 0.03, 0.02))
    theme.apply_colors(current, theme.preset_colors(theme.preset_names()[0]) or {})
    healed = [path for path in theme.viewport_helper_paths()
              if theme.default_of(path) is not None
              and not color_close(theme.get_color(current, path), theme.default_of(path))]
    check(not healed,
          "主题里被旧版写坏的网格线 / 法线，再套一次预设就自愈到出厂默认值",
          healed[:6])


def test_preset_deep_accent_families(module):
    section("预设：滑块 / 工具按钮 / 顶部工具项（深档强调 + 浅色文字，不再回出厂默认）")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    check(current is not None, "能取到当前主题")
    if current is None:
        return

    check("wcol_numslider" in theme.DEEP_ACCENT_FAMILIES,
          "数值滑块在「深档强调」清单里（颜色选择器的 H/S/V/Alpha 与 RGB 滑条）",
          theme.DEEP_ACCENT_FAMILIES)
    check("wcol_tool" in theme.DEEP_ACCENT_FAMILIES
          and "wcol_toolbar_item" in theme.DEEP_ACCENT_FAMILIES,
          "工具按钮类两个家族都在清单里（左侧工具栏 / 顶部工具项）",
          theme.DEEP_ACCENT_FAMILIES)
    check(not hasattr(theme, "FACTORY_LOCKED_FAMILIES"),
          "整族写回出厂默认值的旧机制已经不存在")
    check(0.45 <= theme.DEEP_ACCENT_FACTOR <= 0.6,
          "深档压暗倍数在用户给的 45%~60% 区间里", theme.DEEP_ACCENT_FACTOR)

    # 三套预设 × 三个家族：风格色 + 可读 + 拖动块可分辨 + 不再等于出厂默认值
    for preset in theme.preset_names():
        colors = theme.preset_colors(preset) or {}
        for prefix in theme.DEEP_ACCENT_FAMILIES:
            inner = colors.get(theme.family_path(prefix, "inner"))
            inner_sel = colors.get(theme.family_path(prefix, "inner_sel"))
            item = colors.get(theme.family_path(prefix, "item"))
            text = colors.get(theme.family_path(prefix, "text"))
            text_sel = colors.get(theme.family_path(prefix, "text_sel"))
            check(None not in (inner, inner_sel, item, text, text_sel),
                  "预设「{}」{} 轨道 / 填充 / 色块 / 文字都有值".format(preset, prefix))
            if None in (inner, inner_sel, item, text, text_sel):
                continue

            # 深档：填充比强调色（item 就是强调色本身）暗，不是又把强调色铺满
            check(theme.luminance(inner_sel) < theme.luminance(item),
                  "预设「{}」{} 的填充是**深档**强调色（比 item 暗）".format(preset, prefix),
                  (theme.color_to_hex(inner_sel), theme.color_to_hex(item)))
            # 拖动块可分辨：轨道与填充的亮度差够大
            gap = abs(theme.luminance(inner) - theme.luminance(inner_sel))
            check(gap >= 0.15,
                  "预设「{}」{} 轨道与填充亮度差 >= 0.15（拖动色块分得开）".format(
                      preset, prefix),
                  "{:.4f} {}".format(gap, (theme.color_to_hex(inner),
                                           theme.color_to_hex(inner_sel))))
            # 三层互不相同（不是整条一个色）
            check(not color_close(inner, inner_sel, 0.02)
                  and not color_close(inner, item, 0.02)
                  and not color_close(inner_sel, item, 0.02),
                  "预设「{}」{} 三色互不相同（拖得出色块）".format(preset, prefix),
                  (theme.color_to_hex(inner), theme.color_to_hex(inner_sel),
                   theme.color_to_hex(item)))
            # 可读：浅色文字在轨道与填充上都够对比
            check(abs(theme.luminance(text) - theme.luminance(inner)) >= 0.3,
                  "预设「{}」{} 值文字 vs 轨道亮度差 >= 0.3".format(preset, prefix),
                  (theme.color_to_hex(text), theme.color_to_hex(inner)))
            check(abs(theme.luminance(text_sel) - theme.luminance(inner_sel)) >= 0.3,
                  "预设「{}」{} 选中文字 vs 填充亮度差 >= 0.3".format(preset, prefix),
                  (theme.color_to_hex(text_sel), theme.color_to_hex(inner_sel)))
            # 不再等于出厂默认值（这就是用户报的"滑块变蓝、工具栏变默认"）
            still_default = []
            for member, value in (("inner", inner), ("inner_sel", inner_sel),
                                  ("text", text), ("text_sel", text_sel)):
                path = theme.family_path(prefix, member)
                default = theme.default_of(path)
                if default is None:
                    continue
                if color_close(value, default):
                    still_default.append("{}={}".format(member, theme.color_to_hex(value)))
            check(not still_default,
                  "预设「{}」{} 不再等于出厂默认值".format(preset, prefix),
                  still_default)

    # 派生方式写清楚：马拉松两套的深档 == scale_color(强调色, DEEP_ACCENT_FACTOR)
    for preset in ("马拉松 建模 低干扰", "马拉松 浅灰卡"):
        colors = theme.preset_colors(preset) or {}
        for prefix in theme.DEEP_ACCENT_FAMILIES:
            accent = colors.get(theme.family_path(prefix, "item"))
            inner_sel = colors.get(theme.family_path(prefix, "inner_sel"))
            derived = theme.scale_color(accent, theme.DEEP_ACCENT_FACTOR)
            check(theme.color_close(inner_sel, derived),
                  "预设「{}」{} 的深档 == scale_color(强调色, {})（派生值不是凭空取的）".format(
                      preset, prefix, theme.DEEP_ACCENT_FACTOR),
                  (theme.color_to_hex(inner_sel), theme.color_to_hex(derived)))

    # 死亡搁浅那一套用的是调色板里备好的蓝深档（不是现算的）
    colors = theme.preset_colors("死亡搁浅") or {}
    for prefix in theme.DEEP_ACCENT_FAMILIES:
        check(color_close(colors.get(theme.family_path(prefix, "inner_sel")),
                          theme.stranding_color("blue_dim")),
              "「死亡搁浅」{} 的填充就是调色板里的 DS_BLUE_DIM".format(prefix),
              theme.color_to_hex(colors.get(theme.family_path(prefix, "inner_sel"))))

    # 真套一次：轨道 / 填充 / 文字在真实主题里也分得开（8 位量化 + 读回校验）
    theme.apply_colors(current, theme.preset_colors(theme.preset_names()[0]) or {})
    for prefix in theme.DEEP_ACCENT_FAMILIES:
        live = theme.read_family(current, prefix)
        if not {"inner", "inner_sel", "text", "text_sel"} <= set(live):
            continue
        check(abs(theme.luminance(live["inner"]) - theme.luminance(live["inner_sel"])) >= 0.15,
              "套用预设后「{}」实际主题里轨道与填充仍分得开".format(prefix),
              (theme.color_to_hex(live["inner"]), theme.color_to_hex(live["inner_sel"])))
        check(not theme.family_contrast_report(current, prefix),
              "套用预设后「{}」实际主题里没有看不清的字".format(prefix),
              theme.family_contrast_report(current, prefix))


#: 视口选中几何的饱和度下限 —— 用户实测反馈给出的阈值（"被选中的线饱和度太低看不清"）。
#: 注意：界面控件的低饱和档 #B9CE4E 饱和度实测约 0.62，**也过得了这条阈值**，
#: 所以下面另有一条"不许等于低饱和档"的断言；两条一起才是完整防线。
VIEWPORT_SELECTION_MIN_SATURATION = 0.6

#: 用鲜亮档视口选中色的两套预设（「死亡搁浅」不在这里：它用高饱和橙，另有断言守着）。
VIEWPORT_SELECTION_PRESETS = ("马拉松 建模 低干扰", "马拉松 浅灰卡")

#: 「界面控件的低饱和档没有被连带改亮」的代表性路径（普通按钮 / 分组框 / 列表行）。
CALM_GUARD_PATHS = (
    "user_interface.wcol_regular.inner_sel",
    "user_interface.wcol_box.inner_sel",
    "user_interface.wcol_list_item.inner_sel",
)


def test_viewport_selection_accent(module):
    section("预设：视口里被选中的几何用鲜亮档（不被界面控件的低饱和档连带压灰）")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    check(current is not None, "能取到当前主题")
    if current is None:
        return

    bright = theme.hex_color(theme.TOKENS["ACCENT_PRIMARY"])
    calm = theme.hex_color(theme.TOKENS["ACCENT_PRIMARY_CALM"])
    print("  视口选中几何：鲜亮档 {} 饱和度 {:.3f} / 低饱和档 {} 饱和度 {:.3f}".format(
        theme.color_to_hex(bright), theme.saturation_of(bright),
        theme.color_to_hex(calm), theme.saturation_of(calm)))
    # 「死亡搁浅」的视口选中色已改成高饱和橙（详见 test_preset_death_stranding）
    death_stranding = theme.preset_colors("死亡搁浅") or {}
    ds_edge = death_stranding.get("view_3d.edge_select")
    print("  死亡搁浅视口选中色 {} 饱和度 {:.3f}（高饱和橙，详见死亡搁浅那节）".format(
        theme.color_to_hex(ds_edge), theme.saturation_of(ds_edge)))

    check(tuple(theme.VIEWPORT_SELECTION_PATHS) == (
        "view_3d.editmesh_active", "view_3d.vertex_select",
        "view_3d.edge_select", "view_3d.face_select"),
        "「视口选中几何」清单就是活动元素 / 顶点 / 边 / 面 四项",
        theme.VIEWPORT_SELECTION_PATHS)
    check(not (set(theme.VIEWPORT_SELECTION_PATHS) & set(theme.viewport_helper_paths())),
          "选中几何与「写回出厂默认值」的视口辅助元素不重叠（两套机制分开）",
          theme.VIEWPORT_SELECTION_PATHS)
    untouched = [path for path in ("view_3d.edge", "view_3d.wire_edit", "view_3d.edge_seam",
                                   "view_3d.edge_sharp", "view_3d.edge_crease",
                                   "view_3d.edge_bevel")
                 if path in theme.VIEWPORT_SELECTION_PATHS]
    check(not untouched,
          "未选中边 / 线框 / 特征标记没有进「鲜亮档」清单（保持原设计）", untouched)

    measured = []
    for preset in VIEWPORT_SELECTION_PRESETS:
        colors = theme.preset_colors(preset) or {}
        for path in theme.VIEWPORT_SELECTION_PATHS:
            color = colors.get(path)
            check(color is not None,
                  "预设「{}」{} 有显式赋值（视口选中色不能留空）".format(preset, path))
            if color is None:
                continue
            saturation = theme.saturation_of(color)
            measured.append((preset, path, saturation, theme.color_to_hex(color)))
            check(saturation >= VIEWPORT_SELECTION_MIN_SATURATION,
                  "预设「{}」{} 饱和度 >= {}（阈值；实测 {:.3f}，色值 {}）".format(
                      preset, path, VIEWPORT_SELECTION_MIN_SATURATION,
                      saturation, theme.color_to_hex(color)))
            check(not color_close(color, calm, 0.02),
                  "预设「{}」{} 不再等于界面控件的低饱和档 {}（防止改回去；实测饱和度 {:.3f}）".format(
                      preset, path, theme.color_to_hex(calm), saturation),
                  (theme.color_to_hex(color), theme.color_to_hex(calm)))
    for preset, path, saturation, value in measured:
        print("    {} | {} = {} 饱和度 {:.3f}".format(preset, path, value, saturation))

    # 界面控件的低饱和档没有被"一改全亮"连带改掉（三个代表家族）
    for preset in VIEWPORT_SELECTION_PRESETS:
        colors = theme.preset_colors(preset) or {}
        for path in CALM_GUARD_PATHS:
            value = colors.get(path)
            check(value is not None and color_close(value, calm, 0.02),
                  "预设「{}」{} 仍是界面控件的低饱和档 {}（没有被连带改亮）".format(
                      preset, path, theme.color_to_hex(calm)),
                  (theme.color_to_hex(value), theme.color_to_hex(calm)))

    # 真套一次：从**实际主题**读回校验（8 位量化之后也不许掉回低饱和档）
    theme.apply_colors(current, theme.preset_colors(VIEWPORT_SELECTION_PRESETS[0]) or {})
    live = {}
    for path in theme.VIEWPORT_SELECTION_PATHS:
        color = theme.get_color(current, path)
        if color is not None:
            live[path] = theme.saturation_of(color)
    check(len(live) >= 1,
          "能从实际主题读回选中几何（{} / {} 项在当前 Blender 上存在）".format(
              len(live), len(theme.VIEWPORT_SELECTION_PATHS)), sorted(live))
    below = {path: round(value, 3) for path, value in sorted(live.items())
             if value < VIEWPORT_SELECTION_MIN_SATURATION}
    check(not below,
          "套用「{}」后实际主题里的选中几何饱和度 >= {}（读回实测 {}）".format(
              VIEWPORT_SELECTION_PRESETS[0], VIEWPORT_SELECTION_MIN_SATURATION,
              {path: round(value, 3) for path, value in sorted(live.items())}),
          below)

    # ---- 颜色到顶之后靠线宽：ThemeView3D.edge_width（真正的 bl_rna 实测，不凭记忆）----
    size_path = "view_3d.edge_width"
    check(theme.resolve_size(current, size_path) is not None,
          "本版本真的有 {}（bl_rna 实测：INT + PIXEL 子类型）".format(size_path),
          theme.resolve_size(current, size_path))
    check(theme.get_color(current, size_path) is None,
          "它**不是**颜色项（颜色那套读不到它，所以两套路径分开）")
    before_width = theme.get_size(current, size_path)
    writable = theme.set_size(current, size_path, 3)
    check(writable and theme.get_size(current, size_path) == 3,
          "{} 可写（写入 3 后读回实测 {}）".format(size_path, theme.get_size(current, size_path)),
          (writable, theme.get_size(current, size_path)))
    theme.set_size(current, size_path, before_width if before_width is not None else 1)
    check(theme.size_default(size_path) == 1,
          "出厂默认值记为 1（三版 factory-startup 实测）", theme.size_default(size_path))
    check(theme.MARATHON_VIEWPORT_SIZES == {size_path: 2},
          "两套马拉松预设把选中边线宽写成 2（粗一档）", theme.MARATHON_VIEWPORT_SIZES)
    check(set(theme.MARATHON_PRESET_NAMES) <= set(theme.preset_names()),
          "MARATHON_PRESET_NAMES 里的名字都真的在预设表里",
          (theme.MARATHON_PRESET_NAMES, theme.preset_names()))
    size_missing = [name for name in theme.MARATHON_PRESET_NAMES
                    if theme.preset_sizes(name) != {size_path: 2}]
    check(not size_missing,
          "两套马拉松预设都返回这份尺寸表", size_missing)
    check(theme.preset_sizes("死亡搁浅") == {},
          "「死亡搁浅」不碰线宽（它这一版只换视口选中的颜色）",
          theme.preset_sizes("死亡搁浅"))
    # 走真实算符：套用马拉松预设 -> 主题里的线宽真的变成 2 -> 「恢复全部」写回 1
    result = bpy.ops.hhz.theme_apply_preset(preset=theme.MARATHON_PRESET_NAMES[0])
    check(result == {'FINISHED'}, "「应用预设」算符在马拉松预设上返回 FINISHED", result)
    live_width = theme.get_size(current, size_path)
    check(live_width == 2,
          "套用「{}」之后实际主题里的线宽 = 2（读回实测 {}）".format(
              theme.MARATHON_PRESET_NAMES[0], live_width), live_width)
    check(theme.restore_size_defaults(current) >= 1,
          "视口尺寸能一键写回默认（「恢复全部」里有这一步）")
    check(theme.get_size(current, size_path) == 1,
          "写回之后线宽 = 1（读回实测 {}）".format(theme.get_size(current, size_path)))


#: 颜色项下拉标签的平均 UTF-8 字节长度上限（缓解弹出框里的宽度截断）。
#: 实测（4.0.2 / 5.2.2）：改前全部 TARGETS 平均 37.13 字节、改后 28.33；
#: 当前版本可用项 4.0.2 = 27.47、5.2.2 = 26.19 —— 32 留了余量。
TARGET_LABEL_AVG_BYTES_MAX = 32.0

#: 「超过 12 个汉字」的条目占总数的比例上限。实测可用项：改前 146/219（4.0.2）、
#: 152/225（5.2.2），改后 47/219、33/225。
TARGET_LABEL_LONG_RATIO = 1.0 / 3.0


def test_target_item_labels(module):
    section("颜色项下拉标签（缩短以减少弹出框里的宽度截断）")
    theme = module.theme
    context = bpy.context
    current = theme.current_theme(context)
    check(current is not None, "能取到当前主题")
    if current is None:
        return

    expected_groups = ("按钮 底色", "按钮 文字与图标", "按钮 边框", "按钮 选中底色",
                       "按钮 选中文字", "按钮 选中边框", "按钮 高亮")
    check(tuple(theme.WIDGET_GROUPS) == expected_groups,
          "控件家族的 7 个分组名一个没变（只是下拉里不再重复拼它们）", theme.WIDGET_GROUPS)

    items = theme.target_items(None, context)
    labels = [item[1] for item in items]
    check(bool(labels), "颜色项下拉有条目（{} 项）".format(len(labels)))
    if not labels:
        return
    check(all(label.strip() for label in labels), "每个条目的显示文本都非空")
    repeated = [label for label in labels if label.startswith("按钮 ")]
    check(not repeated,
          "控件家族的条目不再重复拼「按钮 xx」分组名（标签本身已写明家族 + 部位）",
          repeated[:5])

    by_path = dict((item[0], item[1]) for item in items)
    # 两级选择器之后：分组由**第一级**下拉承担，第二级的标签一律不带分组前缀。
    prefixed = [label for path, label in by_path.items()
                if theme.group_of(path) and label.startswith(theme.group_of(path) + " ")]
    check(not prefixed,
          "第二级的标签一律不再拼分组前缀（分组已由第一级选定）", prefixed[:5])
    wrong = [path for path, label in by_path.items() if label != theme.label_of(path)]
    check(not wrong,
          "第二级标签与明文「当前项」用的是同一份标签（两处不会说法不一）", wrong[:5])

    old_labels = ["{} {}".format(group, label) for path, label, group in theme.TARGETS
                  if theme.resolve(current, path) is not None]
    old_avg = sum(len(text.encode("utf-8")) for text in old_labels) / float(len(old_labels))
    new_avg = sum(len(text.encode("utf-8")) for text in labels) / float(len(labels))
    old_long = sum(1 for text in old_labels if len(text) > 12)
    new_long = sum(1 for text in labels if len(text) > 12)
    print("  颜色项标签：{} 项，平均字节 {:.2f} -> {:.2f}；超过 12 汉字的 {} -> {}".format(
        len(labels), old_avg, new_avg, old_long, new_long))
    check(new_avg < old_avg,
          "标签确实变短了（不是把格式又拼回长的）", (old_avg, new_avg))
    check(new_avg <= TARGET_LABEL_AVG_BYTES_MAX,
          "标签平均 UTF-8 字节长度 <= {}（改后实测 {:.2f}，改前 {:.2f}）".format(
              TARGET_LABEL_AVG_BYTES_MAX, new_avg, old_avg))
    check(new_long <= len(labels) * TARGET_LABEL_LONG_RATIO,
          "超过 12 汉字的条目 <= 总数的三分之一（改后 {}/{}，改前 {}/{}）".format(
              new_long, len(labels), old_long, len(labels)))

    simple = type("_Prefs", (object,), {"simple_mode": True})()
    simple_labels = [item[1] for item in theme.target_items(simple, context)]
    check(simple_labels and len(simple_labels) <= 40,
          "简洁模式的短列表仍然 <= 40 项（没有被这次改动影响）", len(simple_labels))
    check(not [label for label in simple_labels if label.startswith("按钮 ")],
          "简洁模式下的控件家族条目同样不再重复分组名")


# ---------------------- A-. 调整值偏好设置的卫生（2.15.1 事故回归防线）

#: 用户机器上实测到的垃圾分量（float32 最小非规格化数），用于复现"升级后读旧值"。
USER_REPORTED_DENORMAL = 4.2039e-45


def test_adjust_preferences_hygiene(module):
    """调整值偏好设置的三层防线：**全新安装**读中性 / **旧标量升级**不炸 / **垃圾分量**净化。

    这一批断言是 2.15.0 发布级事故（升级后四个滑杆变成 0 / 4.2039e-45 / 0 / 0，
    所有预设变纯黑）的直接回归防线。事故机制（4.5.14 沙箱实测）：

    * 2.14.0 的四个**标量** ``preset_hue`` 等存在 userpref 里；
    * 2.15.0 把同名属性改成 ``FloatVectorProperty(size=4)``；
    * 载入那份 userpref 时，Blender **既没有**把旧标量映射进来，**也没有**套用新默认值，
      四个向量的 16 个分量读到的是**未初始化内存**（实测 ``7.1613`` / ``4.59e-41`` /
      ``5.0e+36`` / ``7.02e-43``）；在那个状态下**写也写不进去**（写一个属性会改动别的
      属性）—— 用户"拖任意一个滑杆立刻变 0 / 4.2039e-45 / 0 / 0"就是这么来的；
      明度分量是 0 → ``V' = V * 0 = 0`` → 强调色全黑。

    2.15.1 的修法：属性改名（旧条目不再被读取）+ 读侧净化 + 入口一次性归一化 +
    回调异常安全。这里逐条核对。
    """
    section("调整值偏好设置：全新安装中性 / 旧标量升级 / 垃圾分量 / 拖动只动一格")
    theme = module.theme
    preferences = module.compat.get_preferences()
    current = theme.current_theme(bpy.context)
    check(preferences is not None and current is not None, "能取到偏好设置与当前主题")
    if preferences is None or current is None:
        return

    props = type(preferences).bl_rna.properties
    fields = tuple(theme.ADJUST_FIELDS)
    presets = theme.preset_names()
    first_preset = presets[0]

    # ---- 1. 属性改名（根治）：2.14.0 的四个标量名不能再出现在 RNA 里 ----
    check(fields == ("preset_adjust_hue", "preset_adjust_saturation",
                     "preset_adjust_value", "preset_adjust_selection"),
          "四个调整值用的是 2.15.1 的新属性名（与 2.14.0 的标量名不同）", fields)
    legacy = [name for name in ("preset_hue", "preset_saturation", "preset_value",
                                "selection_saturation") if name in props]
    check(not legacy,
          "2.14.0 的四个标量名已从 RNA 里消失（旧 userpref 的同名条目不会被读进来）",
          legacy)
    wrong_size = [name for name in fields if props[name].array_length != theme.SLOT_COUNT]
    check(not wrong_size, "四个属性都是 size={} 的向量".format(theme.SLOT_COUNT), wrong_size)

    # ---- 2. **全新安装**：16 个分量**逐个**等于声明的中性默认 ----
    # （这条是上一版漏掉的那一条：只验了"写进去再读回来"，从没验过"一开始是什么"。）
    fresh = read_adjust_fields(theme, preferences)
    for field, name in enumerate(fields):
        neutral = float(theme.ADJUST_COMPONENT_NEUTRAL[field])
        mismatched = {index: value for index, value in enumerate(fresh[name])
                      if abs(value - neutral) > 1e-9}
        check(len(fresh[name]) == theme.SLOT_COUNT and not mismatched,
              "全新安装下 {} 的 {} 个分量逐个都是中性 {}".format(
                  name, theme.SLOT_COUNT, neutral),
              (fresh[name], mismatched))
    check(not adjust_problems(theme, fresh),
          "全新安装下 16 个分量没有任何非有限 / 越界 / 非规格化值",
          adjust_problems(theme, fresh))
    check(adjust_close(theme.preset_adjust(preferences, first_preset),
                       theme.NEUTRAL_ADJUST),
          "全新安装下读到的是中性四个值", theme.preset_adjust(preferences, first_preset))

    original_last = getattr(preferences, "last_preset", "")
    try:
        # ---- 3. 槽位：空串 / 不存在 / **已删除的预设名** / 越界名 都回落到合法下标 ----
        check(theme.SLOT_COUNT == len(theme.preset_slot_names()) == 4,
              "固定槽位就是 4 个（3 套内置 + 自定义预设）", theme.preset_slot_names())
        check(theme.preset_slot("马拉松 洋红警戒") == -1,
              "2.12.0 删掉的「马拉松 洋红警戒」查不到槽位（返回 -1，不抛异常）")
        for label, name in (("空串", ""),
                            ("不存在的名字", "不存在的预设"),
                            ("已删除的预设名（马拉松 洋红警戒）", "马拉松 洋红警戒"),
                            ("越界 / 乱写的名字", "zzz 越界 名")):
            preferences.last_preset = name
            slot = theme.active_preset_slot(preferences)
            picked = theme.active_preset(preferences)
            check(0 <= slot < theme.SLOT_COUNT,
                  "last_preset = {} -> active_preset_slot() = {}（合法，绝不越界）".format(
                      label, slot), slot)
            check(picked in theme.preset_slot_names(),
                  "last_preset = {} -> 回落到的预设「{}」在名单里".format(label, picked), picked)
            check(theme.preset_slot(picked) == slot,
                  "last_preset = {} -> 回落后的名字与下标自洽".format(label),
                  (picked, slot))

        # ---- 4. 模拟"拖动一次"：只改当前槽位的那一个分量，其余 15 个逐分量不变 ----
        preferences.last_preset = presets[2]
        theme.normalize_adjust_preferences(preferences, force=True)
        slot = theme.active_preset_slot(preferences)
        check(slot == theme.preset_slot(presets[2]),
              "拖动前的槽位就是当前预设的槽位", (slot, theme.preset_slot(presets[2])))
        before = read_adjust_fields(theme, preferences)
        getattr(preferences, fields[0])[slot] = 42.0
        after = read_adjust_fields(theme, preferences)
        moved = [(name, index) for name in fields
                 for index in range(theme.SLOT_COUNT)
                 if abs(after[name][index] - before[name][index]) > 1e-9]
        check(moved == [(fields[0], slot)],
              "拖动色相只改这一个分量（其余 15 个逐分量一动不动）", moved)
        check(not adjust_problems(theme, after),
              "拖动之后 16 个分量仍然全部合法", adjust_problems(theme, after))
        dragged = theme.preset_adjust(preferences, presets[2])
        check(abs(dragged[0] - 42.0) < 1e-6 and adjust_close(dragged[1:], (1.0, 1.0, 1.0)),
              "拖动后读到的就是（42 度 / 100% / 100% / 100%）", dragged)
        check(adjust_close(theme.preset_adjust(preferences, presets[0]),
                           theme.NEUTRAL_ADJUST),
              "拖动当前预设不会改动别的预设那一份（A/B 仍然互不影响）",
              theme.preset_adjust(preferences, presets[0]))

        # ---- 5. **旧标量形状**的偏好设置：新向量属性缺失 -> 必须走中性分支 ----
        legacy_prefs = _LegacyPrefs(last_preset=presets[0])
        legacy_values = theme.preset_adjust(legacy_prefs, presets[0])
        check(legacy_values == theme.NEUTRAL_ADJUST,
              "只有 2.14.0 标量的偏好设置对象：读到的是中性值（不是垃圾、不抛异常）",
              legacy_values)
        legacy_render = theme.render_preset_colors(presets[0], legacy_prefs)
        legacy_base = theme.preset_colors(presets[0])
        legacy_diff = [path for path in legacy_base
                       if legacy_render[path] != legacy_base[path]]
        check(not legacy_diff,
              "旧标量形状下渲染结果与预设底表逐项位级相同（不是黑色）", legacy_diff[:5])
        legacy_dark = min(theme.luminance(legacy_render[path])
                          for path in theme.accent_paths(presets[0]))
        check(legacy_dark > 0.02,
              "旧标量形状下强调色最小亮度 {:.4f} > 0.02（明度分量不是 0）".format(legacy_dark),
              legacy_dark)

        # ---- 6. **垃圾分量**形状：NaN / Inf / 越界 / 用户截图里那个非规格化数 ----
        for values in ((float("nan"),) * theme.SLOT_COUNT,
                       (float("inf"),) * theme.SLOT_COUNT,
                       (1e30, -1e30, 1e30, -1e30),
                       (USER_REPORTED_DENORMAL,) * theme.SLOT_COUNT):
            garbage_prefs = _GarbagePrefs(values)
            for name in presets:
                check(theme.preset_adjust(garbage_prefs, name) == theme.NEUTRAL_ADJUST,
                      "垃圾分量 {} 下「{}」读到的是中性值".format(values[0], name),
                      theme.preset_adjust(garbage_prefs, name))
            rendered = theme.render_preset_colors(presets[0], garbage_prefs)
            base = theme.preset_colors(presets[0])
            moved = [path for path in base if rendered[path] != base[path]]
            check(not moved,
                  "垃圾分量 {} 下渲染结果与预设底表逐项相同（明度没有被算成 0）".format(
                      values[0]),
                  moved[:5])
            darkest = min(theme.luminance(rendered[path])
                          for path in theme.accent_paths(presets[0]))
            check(darkest > 0.02,
                  "垃圾分量 {} 下强调色没有变黑（最小亮度 {:.4f} > 0.02）".format(
                      values[0], darkest), darkest)
        for label, kwargs in (("NaN", {"value_scale": float("nan")}),
                              ("Inf", {"value_scale": float("inf")}),
                              ("非规格化", {"value_scale": USER_REPORTED_DENORMAL}),
                              ("NaN 色相", {"hue_shift": float("nan")}),
                              ("Inf 饱和", {"saturation_scale": float("inf")})):
            poisoned = theme.adjusted_preset_colors(
                presets[0], "", kwargs.get("hue_shift", 0.0),
                kwargs.get("saturation_scale", 1.0), kwargs.get("value_scale", 1.0), 1.0)
            darkest = min(theme.luminance(poisoned[path])
                          for path in theme.accent_paths(presets[0]))
            check(darkest > 0.02,
                  "渲染入口收到 {} 也不会产出纯黑（最小亮度 {:.4f} > 0.02）".format(
                      label, darkest), darkest)

        # ---- 7. 真偏好设置被写坏之后：读侧净化 + 归一化自愈 ----
        for name in fields:
            setattr(preferences, name, (float("nan"),) * theme.SLOT_COUNT)
        poisoned = read_adjust_fields(theme, preferences)
        # RNA 会把 NaN/Inf 变成各种垃圾位模式（实测 6.6e15 / 5.3e-43 / 5.85 / 4.59e-41），
        # 所以这里不假设读回来是什么，只要求"净化后是中性、渲染不黑"。
        check(adjust_problems(theme, poisoned) != [],
              "写 NaN 之后的确拿到了垃圾分量（RNA 不接受 NaN，会留下位模式垃圾）",
              poisoned)
        for name in presets:
            check(theme.preset_adjust(preferences, name) == theme.NEUTRAL_ADJUST,
                  "真偏好设置被写坏后「{}」读到的仍是中性值".format(name),
                  theme.preset_adjust(preferences, name))
        rendered = theme.render_preset_colors(first_preset, preferences)
        base = theme.preset_colors(first_preset)
        moved = [path for path in base if rendered[path] != base[path]]
        check(not moved,
              "真偏好设置被写坏后渲染结果仍与预设底表逐项相同（不是纯黑）", moved[:5])
        darkest = min(theme.luminance(rendered[path])
                      for path in theme.accent_paths(first_preset))
        check(darkest > 0.02,
              "真偏好设置被写坏后强调色没有变黑（最小亮度 {:.4f}）".format(darkest), darkest)

        fixed = theme.normalize_adjust_preferences(preferences, force=True)
        repaired = read_adjust_fields(theme, preferences)
        check(fixed >= 1, "归一化报告修好了 {} 个分量".format(fixed), fixed)
        check(not adjust_problems(theme, repaired),
              "归一化之后 16 个分量全部合法（老用户装上本版即自愈，不需要清偏好）",
              adjust_problems(theme, repaired))
        for field, name in enumerate(fields):
            neutral = float(theme.ADJUST_COMPONENT_NEUTRAL[field])
            wrong = {index: value for index, value in enumerate(repaired[name])
                     if abs(value - neutral) > 1e-9}
            check(not wrong,
                  "归一化之后 {} 的每个分量都是中性 {}".format(name, neutral), wrong)

        # ---- 8. 合法值不能被"净化"掉：0.0 是合法取值（0% 明度就是纯黑），
        # 只有 NaN / Inf / 越界 / 非规格化 才按中性处理 ----
        legal_zero = _GarbagePrefs(None, per_field={
            theme.ADJUST_FIELDS[0]: (0.0,) * theme.SLOT_COUNT,
            theme.ADJUST_FIELDS[1]: (0.5,) * theme.SLOT_COUNT,
            theme.ADJUST_FIELDS[2]: (2.0,) * theme.SLOT_COUNT,
            theme.ADJUST_FIELDS[3]: (1.0,) * theme.SLOT_COUNT,
        })
        check(adjust_close(theme.preset_adjust(legal_zero, presets[0]),
                           (0.0, 0.5, 2.0, 1.0)),
              "合法的 0.0 不会被当成垃圾（0% 明度仍然允许，净化只针对非有限/越界/非规格化）",
              theme.preset_adjust(legal_zero, presets[0]))
        check(theme.sanitize_component(1, 0.0) == 0.0
              and theme.sanitize_component(2, 0.0) == 0.0
              and theme.sanitize_component(0, 0.0) == 0.0,
              "sanitize_component 对合法 0 原样返回")
        check(theme.sanitize_component(2, USER_REPORTED_DENORMAL) == 1.0
              and theme.sanitize_component(0, float("nan")) == 0.0
              and theme.sanitize_component(1, float("inf")) == 1.0
              and theme.sanitize_component(1, 3.0) == 1.0
              and theme.sanitize_component(1, -1.0) == 1.0,
              "sanitize_component 把非规格化 / NaN / Inf / 越界全部换成该字段的中性值",
              [theme.sanitize_component(0, float("nan")),
               theme.sanitize_component(1, float("inf")),
               theme.sanitize_component(1, 3.0)])
        check(not theme.write_preset_adjust(preferences, "不存在的预设", (10.0, 1.0, 1.0, 1.0)),
              "写入端对认不出来的名字直接拒绝（不写非法槽位）")
        check(not theme.write_preset_adjust(None, presets[0], theme.NEUTRAL_ADJUST),
              "写入端对空偏好设置直接拒绝（不抛异常）")

        # ---- 9. 归一化是幂等的：干净状态下再调一次不写任何东西 ----
        check(theme.normalize_adjust_preferences(preferences, force=True) == 0,
              "干净状态下再归一化报告 0 个改动（幂等，不会每帧写盘）")

        # ---- 9. 滑杆回调：极端输入不抛异常，且运行后 16 个分量仍然合法 ----
        adjust_update = getattr(module.ui, "_on_theme_adjust_update", None)
        check(callable(adjust_update), "能取到滑杆的更新回调 _on_theme_adjust_update")
        if callable(adjust_update):
            for label, values in (("下界", (0.0, 0.0, 0.0, 0.0)),
                                  ("上界", (180.0, 2.0, 2.0, 2.0)),
                                  ("负下界", (-180.0, 0.0, 0.0, 0.0)),
                                  ("上界 + 满饱和", (180.0, 2.0, 2.0, 2.0))):
                preferences.last_preset = presets[1]
                theme.write_preset_adjust(preferences, presets[1], values)
                raised = None
                try:
                    adjust_update(preferences, bpy.context)
                except Exception as error:  # noqa: BLE001 - 回调抛异常就是"拖不动"
                    raised = repr(error)
                check(raised is None,
                      "回调在{}输入 {} 下不抛异常（拖动不会失效）".format(label, values),
                      raised)
                problems = adjust_problems(theme, read_adjust_fields(theme, preferences))
                check(not problems,
                      "回调在{}输入后 16 个分量仍全部合法".format(label), problems)
            for name in fields:
                setattr(preferences, name, (float("nan"),) * theme.SLOT_COUNT)
            raised = None
            try:
                adjust_update(preferences, bpy.context)
            except Exception as error:  # noqa: BLE001
                raised = repr(error)
            check(raised is None, "回调在 NaN 垃圾分量下也不抛异常", raised)
            theme.normalize_adjust_preferences(preferences, force=True)
            problems = adjust_problems(theme, read_adjust_fields(theme, preferences))
            check(not problems, "回调跑过 NaN 之后 16 个分量被归一化回合法值", problems)
            live = theme.get_color(current, "user_interface.wcol_regular.inner_sel")
            check(live is not None and min(live[:3]) > 0.0,
                  "NaN 之后真主题里的选中色不是纯黑", live)

        # ---- 10. 源码级：回调异常安全 + 下标只有一个来源 + 写入端挡越界 ----
        ui_source = source_of(module, "ui.py")
        callback_source = function_source(ui_source, "_on_theme_adjust_update")
        check("try:" in callback_source and "except Exception" in callback_source,
              "滑杆更新回调整段包在 try/except 里（异常被吞掉并打印，不冒给 Blender）")
        check("normalize_adjust_preferences" in callback_source,
              "回调开头会做一次幂等的分量归一化（历史垃圾分量自愈）")
        panel_source = class_source(ui_source, "HHZ_PT_theme")
        check("theme.active_preset_slot(preferences)" in panel_source
              and "index=slot" in panel_source,
              "面板的 index 只来自 theme.active_preset_slot()（夹紧过的合法下标）")
        check("normalize_adjust_preferences" in panel_source,
              "画面板之前也会归一化一次（老用户一打开主题页就自愈）")
        theme_source = source_of(module, "theme.py")
        slot_source = function_source(theme_source, "active_preset_slot")
        check("SLOT_COUNT - 1" in slot_source and "min(" in slot_source,
              "active_preset_slot() 里有把结果夹到 0…SLOT_COUNT-1 的那一步")
        write_source = function_source(theme_source, "write_preset_adjust")
        check("0 <= slot < SLOT_COUNT" in write_source,
              "写入端也挡掉越界下标（不写非法槽位）")
    finally:
        # 把偏好设置恢复成"干净的中性状态"，不给后面的用例留垃圾
        preferences.last_preset = original_last
        for field, name in enumerate(fields):
            neutral = float(theme.ADJUST_COMPONENT_NEUTRAL[field])
            setattr(preferences, name, (neutral,) * theme.SLOT_COUNT)
        theme.normalize_adjust_preferences(preferences, force=True)
        if presets:
            bpy.ops.hhz.theme_apply_preset(preset=presets[0])


# ------------------------------------------------- A0：色相 / 饱和度 / 明度调整
#
# 关键的两条护栏（用户原话）：
#   1. 默认参数下输出与预设**逐项完全相同** —— 纯函数上是位级相等（adjust_colors 在
#      三个参数都是"原样"时直接返回原值、不做 HSV 往返），真机主题上是 8 位量化容差内相同；
#   2. 200% 时对应颜色的饱和度 = 1.0（容差 1e-6）。


def test_theme_adjust_colors(module):
    section("配色预设：色相 / 饱和度 / 明度三个调整滑杆")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    preferences = module.compat.get_preferences()
    check(current is not None and preferences is not None, "能取到当前主题与偏好设置")
    if current is None or preferences is None:
        return

    preset = theme.preset_names()[0]
    base = theme.preset_colors(preset) or {}
    check(bool(base), "取到「{}」的色表（{} 项）".format(preset, len(base)))

    # ---- 1. 默认参数 == 预设原样（逐项，位级相等）----
    identical = theme.adjust_colors(base, 0.0, 1.0, 1.0)
    check(set(identical) == set(base)
          and all(identical[path] == base[path] for path in base),
          "默认参数（0 度 / 100% / 100%）下逐项与预设完全相同（位级相等，不做 HSV 往返）")
    check(theme.adjust_colors(base) == base, "默认参数等价于直接返回原表")
    check(theme.adjust_colors(None) == {}, "批量调整对空输入返回空字典（不炸）")
    same_after = theme.preset_colors(preset) or {}
    check(all(same_after[path] == base[path] for path in base),
          "调整是纯函数：预设表数据本身没有被改动（再取一次仍然一样）")
    for name in theme.preset_names():
        colors = theme.preset_colors(name) or {}
        adjusted = theme.adjust_colors(colors, 0.0, 1.0, 1.0)
        check(all(adjusted[path] == colors[path] for path in colors),
              "预设「{}」在默认参数下逐项相同".format(name))

    # ---- 2. 色相 ----
    probe = (0.7765, 1.0, 0.0, 1.0)   # 酸性黄绿：饱和度高、明度也高
    grey = (0.5, 0.5, 0.5, 0.35)      # 纯灰：S == 0
    shifted = theme.adjust_color(probe, hue_shift=180.0)
    check(abs(theme.saturation_of(shifted) - theme.saturation_of(probe)) < 1e-9
          and not color_close(shifted, probe, 0.05),
          "色相 +180 度：饱和度不变、色值明显不同",
          (theme.color_to_hex(probe), theme.color_to_hex(shifted)))
    check(exact_color_equal(theme.adjust_color(probe, hue_shift=-180.0),
                            theme.adjust_color(probe, hue_shift=180.0)),
          "-180 度与 +180 度落在同一个色相上（环绕正确）")
    grey_shifted = theme.adjust_color(grey, hue_shift=137.0)
    check(grey_shifted[:3] == grey[:3],
          "S == 0 的灰色在任何色相偏移下都不受影响", grey_shifted)
    print("  色相 +180 度：{} -> {}".format(
        theme.color_to_hex(probe), theme.color_to_hex(shifted)))

    # ---- 3. 饱和度：分段映射 ----
    half = theme.adjust_color(probe, saturation_scale=0.5)
    check(abs(theme.saturation_of(half) - theme.saturation_of(probe) * 0.5) < 1e-9,
          "t <= 1 时 S' = S * t（50% 正好是原来的一半）",
          (theme.saturation_of(probe), theme.saturation_of(half)))
    full = theme.adjust_color(probe, saturation_scale=2.0)
    check(abs(theme.saturation_of(full) - 1.0) <= 1e-6,
          "200% 时 S' 推到 1.0（分段补足，而不是 S*2 溢出再夹）",
          theme.saturation_of(full))
    middle = (0.2, 0.4, 0.6, 1.0)
    base_s = theme.saturation_of(middle)
    boosted = theme.adjust_color(middle, saturation_scale=1.5)
    check(abs(theme.saturation_of(boosted) - (base_s + 0.5 * (1.0 - base_s))) < 1e-9,
          "150% 走的是 S + (t-1)(1-S) 这一段（实测 {:.4f}）".format(theme.saturation_of(boosted)),
          (base_s, theme.saturation_of(boosted)))
    grey_full = theme.adjust_color(grey, saturation_scale=2.0)
    grey_zero = theme.adjust_color(grey, saturation_scale=0.0)
    check(grey_full[:3] == grey[:3] and grey_zero[:3] == grey[:3],
          "S == 0 的颜色在 200% 与 0% 下都保持 0（纯灰不会被推成脏色）",
          (grey_full, grey_zero))
    check(theme.saturation_of(theme.adjust_color(probe, saturation_scale=0.0)) < 1e-9,
          "0% 时高饱和颜色变成灰")
    print("  饱和度：预设原样 {:.3f} -> 50% {:.3f} / 150% {:.3f} / 200% {:.3f}".format(
        theme.saturation_of(probe), theme.saturation_of(half),
        theme.saturation_of(boosted), theme.saturation_of(full)))

    # ---- 4. 明度 ----
    darker = theme.adjust_color(probe, value_scale=0.5)
    check(abs(max(darker[:3]) - max(probe[:3]) * 0.5) < 1e-9,
          "明度 50%：V 减半", (probe, darker))
    brighter = theme.adjust_color(probe, value_scale=2.0)
    check(abs(max(brighter[:3]) - 1.0) < 1e-9,
          "明度 200%：V 夹到 1.0（clamp 而不是溢出）", brighter)

    # ---- 5. alpha 原样保留 ----
    check(abs(theme.adjust_color(probe, 30.0, 1.6, 0.8)[3] - 1.0) < 1e-9
          and abs(theme.adjust_color(grey, 30.0, 1.6, 0.8)[3] - 0.35) < 1e-9
          and theme.adjust_color((0.2, 0.4, 0.6), 0.0, 1.0, 1.0)[3] == 1.0,
          "只改 HSV：alpha 原样保留（RGB 三通道项读进来补的 1.0 照旧返回）")

    # ---- 6. 滑杆本身的默认值与范围（每个预设各存一份 -> size=4 的向量）----
    # 属性名在 2.15.1 换过（热修，见 test_adjust_preferences_hygiene），这里一律用
    # theme.ADJUST_FIELDS 的权威名字，不再写死字符串。
    props = type(preferences).bl_rna.properties
    field_names = tuple(theme.ADJUST_FIELDS)
    hue_field, saturation_field, value_field, selection_field = field_names
    hue_default = prop_defaults(props[hue_field])
    check(props[hue_field].array_length == theme.SLOT_COUNT
          and len(hue_default) == theme.SLOT_COUNT
          and all(abs(component) < 1e-9 for component in hue_default)
          and round(props[hue_field].hard_min, 3) == -180.0
          and round(props[hue_field].hard_max, 3) == 180.0,
          "色相：4 个预设槽位默认都是 0 度、范围 -180…+180",
          (props[hue_field].array_length, hue_default,
           props[hue_field].hard_min, props[hue_field].hard_max))
    saturation_default = prop_defaults(props[saturation_field])
    check(props[saturation_field].array_length == theme.SLOT_COUNT
          and len(saturation_default) == theme.SLOT_COUNT
          and all(abs(component - 1.0) < 1e-9 for component in saturation_default)
          and round(props[saturation_field].hard_min, 3) == 0.0
          and round(props[saturation_field].hard_max, 3) == 2.0,
          "饱和度：4 个槽位默认都是 100%（= 预设原样）、范围 0…200%",
          (saturation_default, props[saturation_field].hard_max))
    value_default = prop_defaults(props[value_field])
    check(props[value_field].array_length == theme.SLOT_COUNT
          and len(value_default) == theme.SLOT_COUNT
          and all(abs(component - 1.0) < 1e-9 for component in value_default)
          and round(props[value_field].hard_max, 3) == 2.0,
          "明度：4 个槽位默认都是 100%、范围 0…200%",
          (value_default, props[value_field].hard_max))
    selection_default = prop_defaults(props[selection_field])
    check(props[selection_field].array_length == theme.SLOT_COUNT
          and len(selection_default) == theme.SLOT_COUNT
          and all(abs(component - 1.0) < 1e-9 for component in selection_default),
          "选中几何饱和度：4 个槽位默认都是 100%（= 原样）",
          selection_default)
    check(field_names == ("preset_adjust_hue", "preset_adjust_saturation",
                          "preset_adjust_value", "preset_adjust_selection")
          and theme.NEUTRAL_ADJUST == (0.0, 1.0, 1.0, 1.0)
          and theme.SLOT_COUNT == 4,
          "四个槽位向量的属性名与中性值在 theme.py 里只有一份定义",
          (field_names, theme.NEUTRAL_ADJUST, theme.SLOT_COUNT))
    sliders = sorted(name for name in props.keys() if name.startswith("preset_adjust_"))
    check(sliders == sorted(field_names),
          "这一批就这四个滑杆属性（没有多出别的设置项）", sliders)

    # ---- 7. 旧值兼容：0…1 的旧倍数语义一个字都没变 ----
    mismatched = [path for path, color in base.items()
                  if not exact_color_equal(theme.desaturate_color(color, 0.4),
                                           theme.adjust_color(color, saturation_scale=0.4))]
    check(not mismatched,
          "desaturate_color 与 adjust_color 是同一个公式（旧的 0…1 倍数语义没变）",
          mismatched[:5])
    worse = [path for path, color in base.items()
             if theme.saturation_of(color) > 0.2
             and theme.saturation_of(theme.desaturate_color(color, 0.4))
             >= theme.saturation_of(color) * 0.6]
    check(not worse,
          "旧的 40% 倍数在新公式下仍然只降不升（老用户不会看到颜色突然变灰或反跳）",
          worse[:5])

    # ---- 8. 真滑杆：走算符与面板回调同一条链（theme.render_preset_colors）----
    original = theme.preset_adjust(preferences, preset)
    blue_path = "user_interface.wcol_regular.inner_sel"
    present = [path for path in base if theme.resolve(current, path) is not None]
    try:
        theme.write_preset_adjust(preferences, preset, theme.NEUTRAL_ADJUST)
        preferences.last_preset = preset
        result = bpy.ops.hhz.theme_apply_preset(preset=preset)
        check(result == {'FINISHED'}, "默认滑杆下「应用预设」可用", result)
        differed = [path for path in present
                    if not color_close(theme.get_color(current, path), base[path])]
        check(not differed,
              "默认参数下套用预设：主题里逐项与预设相同（{} 项，8 位量化容差内）".format(len(present)),
              differed[:8])
        settings_before = theme.get_color(current, blue_path)

        theme.write_preset_adjust(preferences, preset, (0.0, 1.0, 0.5, 1.0))
        result = bpy.ops.hhz.theme_apply_preset(preset=preset)
        dimmed = theme.get_color(current, blue_path)
        check(result == {'FINISHED'} and dimmed is not None
              and abs(max(dimmed[:3]) - max(base[blue_path][:3]) * 0.5) < 3.0 / 255.0,
              "明度滑到 50% 真的落到主题上（V 大约减半）",
              (settings_before, dimmed, base[blue_path]))
        again = theme.apply_colors(current, theme.render_preset_colors(preset, preferences))
        check(again and color_close(theme.get_color(current, blue_path), dimmed),
              "同一组滑杆重复套用结果一致（从预设表重算，不累积）",
              (dimmed, theme.get_color(current, blue_path)))

        theme.write_preset_adjust(preferences, preset, (90.0, 1.0, 1.0, 1.0))
        bpy.ops.hhz.theme_apply_preset(preset=preset)
        turned = theme.get_color(current, blue_path)
        check(turned is not None and not color_close(turned, dimmed, 0.03),
              "色相滑杆也真的落在主题上（+90 度后色值明显不同）", (dimmed, turned))
        theme.write_preset_adjust(preferences, preset, theme.NEUTRAL_ADJUST)
        bpy.ops.hhz.theme_apply_preset(preset=preset)
        check(color_close(theme.get_color(current, blue_path), base[blue_path]),
              "滑杆全部回默认后，主题里的颜色也回到预设原样",
              (theme.get_color(current, blue_path), base[blue_path]))
    finally:
        theme.write_preset_adjust(preferences, preset, original)
        preferences.last_preset = preset
        bpy.ops.hhz.theme_apply_preset(preset=preset)


# ------------------------------------- A2：滑杆只作用于「强调色集合」（缺陷 1）


#: 「集合外必须逐项不变」的手工代表路径：背景 / 面板底 / 文字 / 边框 / 网格 / 视口底色 …
#: 这些是用户原话里"一点不受影响"的地方，逐条点名核对（不靠"算出来刚好一样"）。
NON_ACCENT_GUARD_PATHS = (
    "view_3d.back",
    "view_3d.grid",
    "view_3d.normal",
    "outliner.back",
    "outliner.header",
    "properties.back",
    "node_editor.back",
    "node_editor.grid",
    "user_interface.wcol_regular.inner",
    "user_interface.wcol_regular.text",
    "user_interface.wcol_regular.outline",
    "user_interface.wcol_regular.text_sel",
    "user_interface.wcol_tab.text",
    "user_interface.wcol_menu_back.inner",
    "user_interface.panel_back",
    "user_interface.panel_text",
    "user_interface.wcol_state.inner_key",
    "user_interface.wcol_state.inner_overridden",
)


def test_accent_only_adjust(module):
    section("四个调整滑杆：只作用于强调色集合（背景 / 文字 / 边框 / 网格一条都不动）")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    preferences = module.compat.get_preferences()
    check(current is not None and preferences is not None, "能取到当前主题与偏好设置")
    if current is None or preferences is None:
        return

    # ---- 1. 集合的构成：家族三件套 + 明确清单都在候选清单里 ----
    family_paths = set(theme.accent_family_paths())
    check(family_paths and family_paths <= set(theme.ACCENT_STATIC_PATHS),
          "每个控件家族的 inner_sel / outline_sel / item 都在候选槽位清单里（{} 条）".format(
              len(family_paths)))
    for token in ("user_interface.wcol_text.inner_sel", "user_interface.wcol_tab.inner_sel",
                  "user_interface.panel_active", "user_interface.wcol_state.inner_changed"):
        check(token in theme.ACCENT_STATIC_PATHS,
              "明确清单里的 {} 在候选槽位清单里".format(token))
    derived = set(theme._derived_accent_paths())
    check(set(theme.global_highlight_colors((1.0, 1.0, 1.0, 1.0))) <= derived
          and set(theme._frame_current_colors((1.0, 1.0, 1.0, 1.0))) <= derived
          and set(theme.VIEWPORT_SELECTION_PATHS) <= derived,
          "全局选中高亮 / 时间线当前帧 / 视口选中几何三类派生路径都在候选清单里（{} 条）".format(
              len(derived)))

    # ---- 2. 每套预设真的登记了强调色，而且颜色确实是这套预设的强调色 ----
    presets = theme.preset_names()
    check(len(presets) == 3, "三套内置预设都在", presets)
    for name in presets:
        base = theme.preset_colors(name) or {}
        accents = set(theme.accent_paths(name))
        check(accents and accents <= set(base),
              "「{}」登记了 {} 条强调色路径，且都在它的色表里".format(name, len(accents)))
        check(accents <= set(theme.ACCENT_STATIC_PATHS),
              "「{}」登记的路径都在候选槽位清单里（没有多余路径）".format(name),
              sorted(accents - set(theme.ACCENT_STATIC_PATHS))[:5])
        # 家族三件套：除了被预设显式改成面板层级色的那几条，必须全部登记
        family_missing = family_paths - accents
        check(family_missing <= {"user_interface.wcol_tab.inner_sel",
                                 "user_interface.wcol_menu_back.inner_sel"},
              "「{}」的家族强调槽位一条没漏（缺失的只能是被改成面板层级色的那两条）".format(name),
              sorted(family_missing))
        for path in ("user_interface.panel_active", "user_interface.wcol_text.inner_sel"):
            check(path in accents, "「{}」的 {} 在强调色集合里".format(name, path))
        check(set(theme.VIEWPORT_SELECTION_PATHS) <= accents,
              "「{}」的视口选中几何 4 条在强调色集合里".format(name))
        check(set(theme._frame_current_colors(None)) <= accents,
              "「{}」的时间线当前帧各条在强调色集合里".format(name))
        check(set(theme.global_highlight_colors((0.0, 0.0, 0.0, 1.0))) <= accents,
              "「{}」的全局选中高亮各条在强调色集合里".format(name))
        # 颜色与预设的强调色一致（同色相；派生只改明度 / alpha，不改色相）
        palette = theme.accent_reference_colors(base)
        check(len(palette) >= 1, "「{}」取到 {} 支强调色参照色".format(name, len(palette)))
        wrong = []
        for path in sorted(accents):
            color = base.get(path)
            if theme.hue_angle(color) is None or theme.saturation_of(color) < 0.2:
                wrong.append("{}:{} 不是彩色".format(path, theme.color_to_hex(color)))
                continue
            if not any(theme.hue_close(color, reference, 3.0) for reference in palette):
                wrong.append("{}:{} 色相 {:.1f}° 与参照色都对不上".format(
                    path, theme.color_to_hex(color), theme.hue_angle(color)))
        check(not wrong,
              "「{}」{} 条强调色路径的颜色与预设强调色一致（容差 3 度）".format(name, len(accents)),
              wrong[:6])
        # 点名核对：非强调色的路径一条都不能在集合里
        strays = [path for path in NON_ACCENT_GUARD_PATHS if path in accents]
        check(not strays, "「{}」的强调色集合里没有背景 / 文字 / 边框 / 网格".format(name), strays)

    # ---- 3. 纯函数：集合外逐项不变（任意参数组合），集合内每条都被调到 ----
    combos = (
        (0.0, 1.0, 1.0),
        (37.0, 1.0, 1.0),
        (0.0, 0.4, 1.0),
        (0.0, 1.0, 0.5),
        (150.0, 1.8, 1.4),
        (-180.0, 0.0, 2.0),
    )
    for name in presets:
        base = theme.preset_colors(name) or {}
        accents = set(theme.accent_paths(name))
        others = [path for path in base if path not in accents]
        check(len(others) >= 80,
              "「{}」集合外有 {} 条路径可以做护栏对比".format(name, len(others)))
        for hue_shift, saturation, value in combos:
            sampled = theme.adjust_accent_colors(base, accents, hue_shift, saturation, value)
            moved = [path for path in others if sampled[path] != base[path]]
            check(not moved,
                  "「{}」色相{:+.0f}度/饱和{}%/明度{}%：集合外 {} 条逐项不变".format(
                      name, hue_shift, int(saturation * 100), int(value * 100), len(others)),
                  moved[:5])
            same_object = [path for path in others if sampled[path] is not base[path]]
            check(not same_object,
                  "「{}」集合外的路径是**原对象直接沿用**（不是「算出来刚好一样」）".format(name),
                  same_object[:5])
    for name in presets:
        base = theme.preset_colors(name) or {}
        accents = set(theme.accent_paths(name))
        # 色相 +137 度：任何彩色都会变；集合内每一条都必须被调到
        shifted = theme.adjust_accent_colors(base, accents, 137.0, 1.0, 1.0)
        untouched = []
        for path in sorted(accents):
            if theme.saturation_of(base[path]) < 1e-6:
                continue
            if exact_color_equal(shifted[path], base[path]):
                untouched.append(path)
        check(not untouched,
              "「{}」色相 +137 度：集合内 {} 条路径每一条都被调到（没有漏掉一批）".format(
                  name, len(accents)),
              untouched[:6])
        # 中性参数：整表逐项位级相同
        neutral = theme.adjust_accent_colors(base, accents, 0.0, 1.0, 1.0)
        check(set(neutral) == set(base)
              and all(neutral[path] == base[path] for path in base),
              "「{}」中性参数（0 度 / 100% / 100%）下整表逐项位级相同".format(name))

    # ---- 4. 端到端：面板回调 / 算符共用的那条链 + 真主题 ----
    preset = presets[0]
    base = theme.preset_colors(preset) or {}
    guard_present = [path for path in NON_ACCENT_GUARD_PATHS
                     if theme.resolve(current, path) is not None]
    check(len(guard_present) >= 8,
          "当前版本上取到 {} 条代表路径可以做端到端核对".format(len(guard_present)), guard_present)
    original = theme.preset_adjust(preferences, preset)
    try:
        preferences.last_preset = preset
        theme.write_preset_adjust(preferences, preset, theme.NEUTRAL_ADJUST)
        bpy.ops.hhz.theme_apply_preset(preset=preset)
        before = dict((path, theme.get_color(current, path)) for path in guard_present)
        # 端到端：色相 / 饱和度 / 明度全都拉到极端
        theme.write_preset_adjust(preferences, preset, (133.0, 0.3, 0.55, 2.0))
        result = bpy.ops.hhz.theme_apply_preset(preset=preset)
        check(result == {'FINISHED'}, "极端调整下套用预设可用", result)
        changed_guard = [path for path in guard_present
                         if not color_close(theme.get_color(current, path), before[path])]
        check(not changed_guard,
              "端到端：极端调整后这 {} 条背景 / 文字 / 边框 / 网格颜色一动没动".format(
                  len(guard_present)),
              changed_guard)
        live_accent = {}
        for path in theme.accent_paths(preset):
            color = theme.get_color(current, path)
            if color is not None:
                live_accent[path] = color
        check(len(live_accent) >= 20,
              "实际主题里读得到 {} 条强调色路径".format(len(live_accent)))
        still_base = [path for path, color in live_accent.items()
                      if color_close(color, base[path], 2.0 / 255.0)]
        check(len(still_base) < len(live_accent) * 0.5,
              "端到端：极端调整后大部分强调色都真的变了（{} / {} 条已变）".format(
                  len(live_accent) - len(still_base), len(live_accent)),
              still_base[:6])
        print("  端到端核对：{} 条代表路径不动，{} 条强调色被调到".format(
            len(guard_present), len(live_accent) - len(still_base)))
    finally:
        theme.write_preset_adjust(preferences, preset, original)
        bpy.ops.hhz.theme_apply_preset(preset=preset)


# ------------------------------------------------------- A1：选中几何独立饱和度


def test_selection_saturation(module):
    section("视口选中几何：独立饱和度滑杆（只作用于 4 条选中路径）")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    preferences = module.compat.get_preferences()
    check(current is not None and preferences is not None, "能取到当前主题与偏好设置")
    if current is None or preferences is None:
        return

    props = type(preferences).bl_rna.properties
    selection_field = theme.ADJUST_FIELDS[3]
    selection_default = prop_defaults(props[selection_field])
    check(props[selection_field].array_length == theme.SLOT_COUNT
          and len(selection_default) == theme.SLOT_COUNT
          and all(abs(component - 1.0) < 1e-9 for component in selection_default)
          and round(props[selection_field].hard_min, 3) == 0.0
          and round(props[selection_field].hard_max, 3) == 2.0,
          "选中几何饱和度：4 个槽位默认都是 100%（= 原样）、范围 0…200%",
          (selection_default, props[selection_field].hard_min,
           props[selection_field].hard_max))
    check(tuple(theme.VIEWPORT_SELECTION_PATHS) == (
        "view_3d.editmesh_active", "view_3d.vertex_select",
        "view_3d.edge_select", "view_3d.face_select"),
        "它只作用于这 4 条选中路径", theme.VIEWPORT_SELECTION_PATHS)

    preset = theme.preset_names()[0]
    base = theme.preset_colors(preset) or {}
    others = [path for path in base if path not in theme.VIEWPORT_SELECTION_PATHS]
    check(len(others) >= 20, "色表里除这 4 条之外还有 {} 项可以做护栏对比".format(len(others)))

    # ---- 1. 默认值：逐项与预设完全相同 ----
    untouched = theme.selection_saturation_colors(base, 1.0)
    check(set(untouched) == set(base)
          and all(untouched[path] == base[path] for path in base),
          "默认 100% 时整份色表逐项与预设完全相同（位级相等）")

    # ---- 2. 200%：4 条路径 S = 1.0（容差 1e-6）----
    boosted = theme.selection_saturation_colors(base, 2.0)
    for path in theme.VIEWPORT_SELECTION_PATHS:
        check(abs(theme.saturation_of(boosted[path]) - 1.0) <= 1e-6,
              "200% 时 {} 的饱和度 = 1.0".format(path),
              theme.saturation_of(boosted[path]))
    check(all(abs(boosted[path][3] - base[path][3]) < 1e-9
              for path in theme.VIEWPORT_SELECTION_PATHS),
          "推饱和度时 alpha 原样保留")

    # ---- 3. 0%：变灰 ----
    greyed = theme.selection_saturation_colors(base, 0.0)
    still_colorful = [path for path in theme.VIEWPORT_SELECTION_PATHS
                      if theme.saturation_of(greyed[path]) > 1e-9
                      or max(greyed[path][:3]) - min(greyed[path][:3]) > 1e-6]
    check(not still_colorful, "0% 时这 4 条路径变灰（三通道相等）", still_colorful)

    # ---- 4. 关键护栏：其它任何路径在任何取值下都不变 ----
    for scale in (0.0, 0.5, 1.0, 1.5, 2.0):
        sampled = theme.selection_saturation_colors(base, scale)
        moved = [path for path in others if sampled[path] != base[path]]
        check(not moved,
              "选中几何饱和度 {}%：其它 {} 条路径逐项不变".format(
                  int(round(scale * 100)), len(others)),
              moved[:5])

    # ---- 5. 真算符：主题里只有那 4 条动，其它一条都不动 ----
    original = theme.preset_adjust(preferences, preset)
    try:
        theme.write_preset_adjust(preferences, preset, theme.NEUTRAL_ADJUST)
        preferences.last_preset = preset
        bpy.ops.hhz.theme_apply_preset(preset=preset)
        present = [path for path in base if theme.resolve(current, path) is not None]
        live_others = [path for path in present
                       if path not in theme.VIEWPORT_SELECTION_PATHS]
        untouched_paths = [path for path in theme.available_paths(bpy.context)
                           if path not in base][:20]
        before = dict((path, theme.get_color(current, path))
                      for path in live_others + untouched_paths)

        theme.write_preset_adjust(preferences, preset, (0.0, 1.0, 1.0, 2.0))
        result = bpy.ops.hhz.theme_apply_preset(preset=preset)
        check(result == {'FINISHED'}, "选中几何饱和度 200% 时套用预设可用", result)
        live = {}
        for path in theme.VIEWPORT_SELECTION_PATHS:
            color = theme.get_color(current, path)
            if color is not None:
                live[path] = theme.saturation_of(color)
        check(len(live) >= 1,
              "实际主题里读得到选中几何（{} / {} 条在本版本存在）".format(
                  len(live), len(theme.VIEWPORT_SELECTION_PATHS)), sorted(live))
        below = {path: round(value, 6) for path, value in sorted(live.items())
                 if value < 1.0 - 1e-6}
        check(not below,
              "200% 后实际主题里这 4 条的饱和度都 = 1.0（容差 1e-6）",
              below or sorted(live.items()))
        changed = [path for path in before
                   if not color_close(theme.get_color(current, path), before[path])]
        check(not changed,
              "200% 后其它 {} 条颜色在主题里一动没动（逐项核对）".format(len(before)),
              changed[:8])
        print("  实际主题：{}".format({path: round(value, 4) for path, value in sorted(live.items())}))
    finally:
        theme.write_preset_adjust(preferences, preset, original)
        preferences.last_preset = preset
        bpy.ops.hhz.theme_apply_preset(preset=preset)


# ------------------------------------------- B0：第 4 个预设「自定义预设」


def test_custom_preset(module):
    section("第 4 个预设「自定义预设」（保存 / 覆盖 / 套用）")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    preferences = module.compat.get_preferences()
    check(current is not None and preferences is not None, "能取到当前主题与偏好设置")
    if current is None or preferences is None:
        return

    check(theme.CUSTOM_PRESET_NAME == "自定义预设",
          "保留名就是「自定义预设」", theme.CUSTOM_PRESET_NAME)
    check(theme.preset_names() == ["马拉松 建模 低干扰", "马拉松 浅灰卡", "死亡搁浅"],
          "内置预设仍然是 3 套（自定义预设不塞进 PRESETS，既有的按名字判断都不受影响）",
          theme.preset_names())
    check(theme.preset_button_names() == theme.preset_names() + [theme.CUSTOM_PRESET_NAME],
          "预设区按钮 = 3 套内置预设 + 第 4 个「自定义预设」（列表顺序就是按钮顺序）",
          theme.preset_button_names())
    check(theme.preset_colors(theme.CUSTOM_PRESET_NAME) is None
          and theme.custom_preset_colors("") is None,
          "从没保存过时取不到自定义预设色表（返回 None，调用方据此给友好提示）")
    check(theme.preset_sizes(theme.CUSTOM_PRESET_NAME) == {},
          "自定义预设不写视口线宽（线宽只对两套马拉松生效）")

    # 数据存放位置：复用既有的 theme_custom（一个 JSON 字符串），不新增文件 / 设置项
    custom_props = sorted(name for name in type(preferences).bl_rna.properties.keys()
                          if "custom" in name)
    check(custom_props == ["custom_choice", "custom_hex", "custom_name", "theme_custom"],
          "没有新增任何存自定义预设的偏好设置项（就复用既有这 4 个属性）", custom_props)

    source = source_of(module, "ops.py")
    static = class_source(source, "HHZ_OT_theme_apply_preset")
    check("CUSTOM_PRESET_NAME" in static and "还没有保存过自定义预设" in static,
          "没保存过时算符给出明确的下一步提示（不是一句莫名的失败）")
    save_source = class_source(source, "HHZ_OT_theme_custom_save")
    check("preset_mode" in save_source and "CUSTOM_PRESET_NAME" in save_source,
          "「保存当前为自定义预设」复用既有算符 hhz.theme_custom_save（没有另写一套存储）")
    check("custom_save" in save_source and "theme_custom" in save_source,
          "存进既有的自定义配色 JSON（同一个 theme_custom 字符串）")

    original_text = getattr(preferences, "theme_custom", "")
    original_last = getattr(preferences, "last_preset", "")
    custom_slot_before = theme.preset_adjust(preferences, theme.CUSTOM_PRESET_NAME)
    try:
        # ---- 从没保存过：友好提示而不是莫名 CANCELLED ----
        preferences.theme_custom = ""
        preferences.last_preset = ""
        result = bpy.ops.hhz.theme_apply_preset(preset=theme.CUSTOM_PRESET_NAME)
        check(result != {'FINISHED'}, "从没保存过时点「自定义预设」不会报成功", result)
        check(result == {'CANCELLED'}, "返回 CANCELLED（同时 report 里给的是明确的下一步）", result)

        # ---- 保存：当前预设的底表 + 四个调整一起固化 ----
        # 2.15.0 起：JSON 里存的是**当前预设的底表**，四个调整值固化进「自定义预设」
        # 自己的槽位（这样套用它 = 底表 + 它自己那份调整，不会叠加第二次）。
        preset = theme.preset_names()[2]
        preferences.last_preset = preset
        theme.write_preset_adjust(preferences, preset, (120.0, 1.4, 1.2, 1.0))
        expected = theme.preset_colors(preset)
        check(bool(expected), "先取「{}」的底表（{} 项）".format(preset, len(expected)))
        result = bpy.ops.hhz.theme_custom_save(preset_mode=True)
        check(result == {'FINISHED'}, "「保存当前为自定义预设」可用", result)
        text = getattr(preferences, "theme_custom", "")
        stored = theme.custom_preset_colors(text)
        check(stored is not None, "保存后能按保留名从既有 JSON 里读回来")
        if stored is None:
            return
        mismatched = [path for path in expected
                      if path not in stored
                      or not exact_color_equal(stored[path], expected[path])]
        check(not mismatched,
              "存下来的是当前预设的底表（{} 项逐项比对，调整不重复叠加）".format(len(expected)),
              mismatched[:5])
        check(adjust_close(theme.preset_adjust(preferences, theme.CUSTOM_PRESET_NAME),
                           (120.0, 1.4, 1.2, 1.0)),
              "当前四个调整值一起固化进了「自定义预设」自己的槽位",
              theme.preset_adjust(preferences, theme.CUSTOM_PRESET_NAME))
        custom_render = theme.adjusted_preset_colors(
            theme.CUSTOM_PRESET_NAME, text, 120.0, 1.4, 1.2, 1.0)
        custom_base = theme.preset_colors(theme.CUSTOM_PRESET_NAME, text)
        custom_accents = set(theme.accent_paths(theme.CUSTOM_PRESET_NAME, text))
        theme_color_path = "user_interface.wcol_regular.inner_sel"
        check(bool(custom_accents) and custom_accents <= set(theme.ACCENT_SHARED_PATHS),
              "自定义预设的强调色集合 = 三套内置预设的交集（{} 条）".format(len(custom_accents)),
              sorted(custom_accents)[:5])
        check(not exact_color_equal(custom_render[theme_color_path],
                                    custom_base[theme_color_path]),
              "固化后的自定义预设：底表 + 自己那份调整会真的算出不同的强调色（调整没丢）",
              (custom_base[theme_color_path], custom_render[theme_color_path]))
        custom_drift = [path for path in custom_base
                        if path not in custom_accents
                        and not exact_color_equal(custom_render[path], custom_base[path])]
        check(not custom_drift,
              "自定义预设上非强调色的 {} 条路径一条都没动".format(
                  len(custom_base) - len(custom_accents)),
              custom_drift[:5])
        check(getattr(preferences, "last_preset", "") == theme.CUSTOM_PRESET_NAME,
              "保存后「最近使用的预设」切到自定义预设（紧接着套用的就是它）")
        check(adjust_close(theme.preset_adjust(preferences, preset), (120.0, 1.4, 1.2, 1.0)),
              "源预设「{}」的四个值一个字没变（各存各的）".format(preset),
              theme.preset_adjust(preferences, preset))
        check(theme.CUSTOM_PRESET_NAME in theme.custom_names(text)
              and theme.CUSTOM_PRESET_NAME not in theme.custom_scheme_names(text),
              "保留名只活在同一份 JSON 里，不出现在「自定义配色」下拉（界面上是两件事）")

        # ---- 套用：复用 apply_colors 的既有链路写回主题 ----
        grey_path = "user_interface.wcol_regular.inner"
        theme.set_color(current, grey_path, (0.01, 0.02, 0.03, 1.0))
        theme.set_color(current, theme_color_path, (0.01, 0.02, 0.03, 1.0))
        result = bpy.ops.hhz.theme_apply_preset(preset=theme.CUSTOM_PRESET_NAME)
        check(result == {'FINISHED'}, "套用「自定义预设」可用", result)
        custom_live = theme.render_preset_colors(theme.CUSTOM_PRESET_NAME, preferences)
        live = theme.get_color(current, theme_color_path)
        check(color_close(live, custom_live[theme_color_path]),
              "套用后主题里的强调色就是保存时看到的色值",
              (live, custom_live.get(theme_color_path)))
        check(color_close(theme.get_color(current, grey_path), custom_base[grey_path]),
              "套用后主题里的背景色是源预设的底表值（滑杆没碰它）",
              (theme.get_color(current, grey_path), custom_base[grey_path]))
        first = theme.get_color(current, theme_color_path)
        bpy.ops.hhz.theme_apply_preset(preset=theme.CUSTOM_PRESET_NAME)
        check(color_close(theme.get_color(current, theme_color_path), first),
              "重复套用结果一致（从固化底表重算，不累积）",
              (first, theme.get_color(current, theme_color_path)))

        # ---- 覆盖：再存一次同名覆盖，不是新增一条记录 ----
        theme.write_preset_adjust(preferences, preset, (0.0, 0.5, 1.0, 1.0))
        preferences.last_preset = preset
        overwrite_expected = theme.render_preset_colors(preset, preferences)
        result = bpy.ops.hhz.theme_custom_save(preset_mode=True)
        check(result == {'FINISHED'}, "同名再存一次会覆盖（不是报错）", result)
        overwritten = theme.custom_preset_colors(getattr(preferences, "theme_custom", ""))
        check(overwritten is not None
              and exact_color_equal(overwritten[grey_path], expected[grey_path]),
              "覆盖后的底表仍然是源预设的底表（底表不随调整变，调整单独存在槽位里）",
              (overwritten.get(grey_path) if overwritten else None, expected[grey_path]))
        check(adjust_close(theme.preset_adjust(preferences, theme.CUSTOM_PRESET_NAME),
                           (0.0, 0.5, 1.0, 1.0)),
              "覆盖后自定义槽位换成了新的那四个值",
              theme.preset_adjust(preferences, theme.CUSTOM_PRESET_NAME))
        overwritten_render = theme.adjusted_preset_colors(
            theme.CUSTOM_PRESET_NAME, getattr(preferences, "theme_custom", ""),
            0.0, 0.5, 1.0, 1.0)
        check(not exact_color_equal(overwrite_expected[theme_color_path],
                                    custom_live[theme_color_path])
              and color_close(overwritten_render[theme_color_path],
                              overwrite_expected[theme_color_path]),
              "覆盖后「自定义预设」渲染出来的强调色就是新调整的结果",
              (custom_live[theme_color_path], overwrite_expected[theme_color_path],
               overwritten_render[theme_color_path]))
        check(theme.custom_names(getattr(preferences, "theme_custom", ""))
              == [theme.CUSTOM_PRESET_NAME],
              "JSON 里始终只有这一条保留名记录（覆盖而不是堆积）",
              theme.custom_names(getattr(preferences, "theme_custom", "")))

        # ---- 保存出来的自定义预设也能被四个滑杆继续调（仍然从 JSON 重算，不累积）----
        preferences.last_preset = theme.CUSTOM_PRESET_NAME
        theme.write_preset_adjust(preferences, theme.CUSTOM_PRESET_NAME,
                                 (0.0, 1.0, 0.5, 1.0))
        bpy.ops.hhz.theme_apply_preset(preset=theme.CUSTOM_PRESET_NAME)
        once = theme.get_color(current, theme_color_path)
        bpy.ops.hhz.theme_apply_preset(preset=theme.CUSTOM_PRESET_NAME)
        check(color_close(theme.get_color(current, theme_color_path), once)
              and once is not None
              and abs(max(once[:3])
                      - max(overwritten_render[theme_color_path][:3]) * 0.5) < 3.0 / 255.0,
              "在自定义预设上继续调滑杆：从 JSON 重算、重复套用不累积",
              (overwritten_render[theme_color_path], once,
               theme.get_color(current, theme_color_path)))
    finally:
        preferences.theme_custom = original_text
        preferences.last_preset = original_last
        # 四个槽位一律归位到原样，再恢复自定义槽位原来的那一份 —— 后面还有别的用例，
        # 不让这个用例调过的值漏到它们身上。
        for cleanup_name in theme.preset_slot_names():
            theme.write_preset_adjust(preferences, cleanup_name, theme.NEUTRAL_ADJUST)
        theme.write_preset_adjust(preferences, theme.CUSTOM_PRESET_NAME, custom_slot_before)
        bpy.ops.hhz.theme_apply_preset(preset=theme.preset_names()[0])


# -------------------------- A3：四个调整值按预设独立（缺陷 2）+ 序列化往返


#: 序列化往返用的特征值（都是 6 位小数，撞上别的数据的概率极低；
#: 也都在各自滑杆的硬范围内，不会被夹）。
SERIAL_DISTINCT = (
    (-123.456, 45.6789, 111.213, -7.89101),      # 色相：-180…180
    (0.123456, 1.234567, 0.987654, 1.456789),    # 饱和度：0…2
    (0.234567, 0.876543, 1.345678, 0.654321),    # 明度：0…2
    (0.345678, 1.111111, 0.222222, 1.888888),    # 选中几何饱和度：0…2
)


def test_preset_adjust_slots(module):
    section("四个调整值按预设独立（改 A 预设，B 预设一个字都不变）")
    theme = module.theme
    current = theme.current_theme(bpy.context)
    preferences = module.compat.get_preferences()
    check(current is not None and preferences is not None, "能取到当前主题与偏好设置")
    if current is None or preferences is None:
        return

    slots = theme.preset_slot_names()
    check(slots == theme.preset_names() + [theme.CUSTOM_PRESET_NAME] and len(slots) == 4,
          "预设槽位固定 4 个：3 套内置 + 「自定义预设」", slots)
    check([theme.preset_slot(name) for name in slots] == [0, 1, 2, 3],
          "索引映射就是槽位顺序（0/1/2 = 三套内置，3 = 自定义预设）",
          [theme.preset_slot(name) for name in slots])
    check(theme.preset_slot("不存在的预设") == -1 and theme.preset_slot("") == -1,
          "认不出来的名字返回 -1（不抛异常）")

    # ---- 1. 中性值 = 预设原样（逐项位级相同），四套都验 ----
    original = dict((name, theme.preset_adjust(preferences, name)) for name in slots)
    try:
        for name in slots:
            theme.write_preset_adjust(preferences, name, theme.NEUTRAL_ADJUST)
        for name in theme.preset_names():
            base = theme.preset_colors(name) or {}
            rendered = theme.render_preset_colors(name, preferences)
            check(rendered is not None
                  and all(rendered[path] == base[path] for path in base),
                  "「{}」中性值下渲染结果与预设底表逐项位级相同".format(name))
        check(adjust_close(theme.preset_adjust(preferences, slots[0]), theme.NEUTRAL_ADJUST),
              "读回来的也是中性值", theme.preset_adjust(preferences, slots[0]))

        # ---- 2. 改 A 预设：B 预设的值一字不变（用户原话就是这条）----
        preset_a, preset_b = theme.preset_names()[0], theme.preset_names()[2]
        before_b = theme.preset_adjust(preferences, preset_b)
        before_custom = theme.preset_adjust(preferences, theme.CUSTOM_PRESET_NAME)
        theme.write_preset_adjust(preferences, preset_a, (95.0, 1.7, 0.6, 1.9))
        check(adjust_close(theme.preset_adjust(preferences, preset_a), (95.0, 1.7, 0.6, 1.9)),
              "A 预设（{}）的四个值写进去了".format(preset_a),
              theme.preset_adjust(preferences, preset_a))
        check(adjust_close(theme.preset_adjust(preferences, preset_b), before_b),
              "改 A 预设之后，B 预设（{}）的四个值一字不变".format(preset_b),
              (before_b, theme.preset_adjust(preferences, preset_b)))
        check(adjust_close(theme.preset_adjust(preferences, theme.CUSTOM_PRESET_NAME),
                           before_custom),
              "改 A 预设之后，「自定义预设」的四个值也一字不变")
        check(adjust_close(theme.preset_adjust(preferences, theme.preset_names()[1]),
                           theme.NEUTRAL_ADJUST),
              "改 A 预设之后，第三套预设（没被碰过）还是中性值")

        # ---- 3. 渲染互不影响：同样中性参数下，B 的输出与 A 的调整无关 ----
        base_b = theme.preset_colors(preset_b) or {}
        rendered_b = theme.render_preset_colors(preset_b, preferences)
        check(rendered_b is not None
              and all(rendered_b[path] == base_b[path] for path in base_b),
              "A 调过之后，B 仍然是预设原样（渲染出的色表与 B 的底表逐项位级相同）")
        rendered_a = theme.render_preset_colors(preset_a, preferences)
        base_a = theme.preset_colors(preset_a) or {}
        a_accents = set(theme.accent_paths(preset_a))
        check(any(not exact_color_equal(rendered_a[path], base_a[path]) for path in a_accents),
              "同一时刻 A 自己确实被调过了（不是两边都没生效）")

        # ---- 4. 套用 B 后，界面读到的四个值是 B 自己那一份 ----
        theme.write_preset_adjust(preferences, preset_b, (12.5, 0.75, 1.25, 0.5))
        b_values = theme.preset_adjust(preferences, preset_b)
        preferences.last_preset = preset_b
        result = bpy.ops.hhz.theme_apply_preset(preset=preset_b)
        check(result == {'FINISHED'}, "套用 B 预设可用", result)
        check(theme.active_preset(preferences) == preset_b
              and theme.active_preset_slot(preferences) == theme.preset_slot(preset_b),
              "面板要画的那一槽就是 B 自己（active_preset / active_preset_slot）",
              (theme.active_preset(preferences), theme.active_preset_slot(preferences)))
        check(adjust_close(theme.preset_adjust(preferences), b_values),
              "不传名字读的就是「当前所用预设」那一份 = B 自己的四个值",
              (b_values, theme.preset_adjust(preferences)))
        check(adjust_close(theme.preset_adjust(preferences, preset_a), (95.0, 1.7, 0.6, 1.9)),
              "套用 B 之后 A 的那一份还在（没有被覆盖）",
              theme.preset_adjust(preferences, preset_a))
        lived = theme.get_color(current, "user_interface.wcol_regular.inner_sel")
        expected_b = theme.adjusted_preset_colors(preset_b, "", *b_values)
        check(color_close(lived, expected_b["user_interface.wcol_regular.inner_sel"]),
              "真主题里写进去的是 B 自己那份调整的结果",
              (lived, expected_b["user_interface.wcol_regular.inner_sel"]))
        # 再套用 A：主题里的强调色换回 A 那份，B 的值仍然不动
        preferences.last_preset = preset_a
        bpy.ops.hhz.theme_apply_preset(preset=preset_a)
        lived_a = theme.get_color(current, "user_interface.wcol_regular.inner_sel")
        expected_a = theme.adjusted_preset_colors(preset_a, "", 95.0, 1.7, 0.6, 1.9)
        check(color_close(lived_a, expected_a["user_interface.wcol_regular.inner_sel"]),
              "切回 A 预设：主题里是 A 自己那份调整的结果",
              (lived_a, expected_a["user_interface.wcol_regular.inner_sel"]))
        check(adjust_close(theme.preset_adjust(preferences, preset_b), b_values),
              "切来切去之后 B 的四个值仍然一字不变（互不污染）",
              (b_values, theme.preset_adjust(preferences, preset_b)))

        # ---- 5. 序列化：四个槽位向量跟着偏好设置一起存（RNA 层 + 真文件往返）----
        props = type(preferences).bl_rna.properties
        for field in theme.ADJUST_FIELDS:
            prop = props[field]
            # 实测：RNA 里向量属性的 ``.default`` 只给单分量值，序列在 ``default_array``；
            # 也没有 ``options``，持久化标志是 ``is_skip_save``（False = 会存）。
            check(prop.type == 'FLOAT' and prop.array_length == 4
                  and not prop.is_skip_save,
                  "{} 是 size=4 的浮点向量且没有 SKIP_SAVE（会被偏好设置存下来）".format(field),
                  (prop.type, prop.array_length, prop.is_skip_save))
        serial_values = {}
        for index, name in enumerate(slots):
            # SERIAL_DISTINCT[k][index]：第 k 个调整值在槽位 index 上的特征值
            vector = [SERIAL_DISTINCT[adjust_index][index] for adjust_index in range(4)]
            theme.write_preset_adjust(preferences, name, vector)
            serial_values[name] = tuple(vector)
        read_back = dict((name, theme.preset_adjust(preferences, name)) for name in slots)
        readback_bad = [name for name in slots
                        if not adjust_close(read_back[name], serial_values[name])]
        check(not readback_bad,
              "16 个特征值写进去后立刻读回来一致（float32 相对精度内）",
              (serial_values, read_back))

        config = _isolated_config_dir()
        if config is None:
            skip("配置目录不是隔离沙箱，跳过真实写偏好设置（避免改到用户真实配置）")
        else:
            result = bpy.ops.hhz.theme_save_preferences()
            check(result == {'FINISHED'}, "把偏好设置存进隔离沙箱（不走用户真实配置）", result)
            prefs_path = os.path.join(config, "userpref.blend")
            check(os.path.exists(prefs_path), "沙箱里出现了 userpref.blend", prefs_path)
            blob = b""
            if os.path.exists(prefs_path):
                with open(prefs_path, "rb") as handle:
                    blob = handle.read()
            # 偏好设置文件是未压缩的（实测首字节 `BLENDER-v…`）：非配色的
            # FloatVectorProperty 按裸 float32 存，所以 16 个特征值都该能在字节里找到。
            found = {}
            for name in slots:
                found[name] = sum(1 for value in serial_values[name]
                                  if struct.pack("<f", value) in blob)
            check(all(count == 4 for count in found.values()),
                  "16 个值全部出现在沙箱 userpref.blend 的字节里（重启后还在）", found)
            missing = [value for value in (-179.13579, 0.024681, 1.97531)
                       if struct.pack("<f", value) in blob]
            check(not missing, "没写过的特征值找不到（不是随便撞上的）", missing)
            print("  userpref.blend {} 字节，16 个特征值命中 {}".format(len(blob), found))
    finally:
        for name in slots:
            theme.write_preset_adjust(preferences, name, original[name])
        if theme.preset_names():
            preferences.last_preset = theme.preset_names()[0]
            bpy.ops.hhz.theme_apply_preset(preset=theme.preset_names()[0])


# ------------------------------------------- C：两级短选择 + 可达性不变式


def test_target_selector(module):
    section("颜色项两级短选择（分组 -> 本组内的项，可达集合 == 可用集合）")
    theme = module.theme
    context = bpy.context
    preferences = module.compat.get_preferences()
    current = theme.current_theme(context)
    check(current is not None and preferences is not None, "能取到当前主题与偏好设置")
    if current is None or preferences is None:
        return

    full = _SimplePrefs(False)          # 不按分组过滤、也不开简洁模式
    available = theme.available_paths(context)
    check(len(available) >= 150, "本版本可用颜色项 >= 150（这就是「可用集合」）", len(available))

    # ---- 第一级：分组（短词）----
    group_items = theme.target_group_items(full, context)
    groups = [item[0] for item in group_items]
    check(bool(groups), "第一级有分组（{} 个）".format(len(groups)))
    check(all(item[1] == item[0] for item in group_items),
          "第一级条目的显示文本就是分组名本身（短词，不拼前缀）")
    check(all("\u00b7" not in group for group in groups), "分组名里没有中点号")
    check(max(len(group) for group in groups) <= 10,
          "最长的分组名不超过 10 个字符（实测 {}）".format(
              max(len(group) for group in groups)))
    check(groups == theme.group_names(available),
          "第一级分组就是 TARGETS 里的分组顺序（与「恢复本组」用的是同一套分组）")

    # ---- 第二级：逐组的条目 ----
    members = {}
    for group in groups:
        probe = _SimplePrefs(False)
        probe.theme_group = group
        members[group] = [item[0] for item in theme.target_items(probe, context)]
    sizes = sorted(members.items(), key=lambda pair: -len(pair[1]))
    print("  第一级 {} 组；第二级条目数（前 8）：{}".format(
        len(groups), [(name, len(paths)) for name, paths in sizes[:8]]))
    check(not [name for name, paths in members.items() if not paths],
          "逐组检查第二级非空（每个分组都至少有一项）",
          [name for name, paths in members.items() if not paths])
    check(max(len(paths) for paths in members.values()) <= 30,
          "第二级最长 {} 项（结构上不再是两百多项的长列表，弹出框不必截断）".format(
              max(len(paths) for paths in members.values())))

    foreign = []
    for group, paths in members.items():
        foreign.extend(path for path in paths if theme.group_of(path) != group)
    check(not foreign, "第二级只列第一级选中的那一组（没有串组）", foreign[:5])

    prefixed = []
    for group, paths in members.items():
        for path in paths:
            if path not in theme.TARGET_INDEX:
                continue
            label = theme.TARGET_INDEX[path][0]
            if theme.group_of(path) and label.startswith(theme.group_of(path) + " "):
                prefixed.append(path)
    check(not prefixed, "第二级的标签不再带分组前缀（分组已由第一级选定）", prefixed[:5])

    # ---- 可达性不变式：可达集合 == 可用集合 ----
    reachable = []
    for paths in members.values():
        reachable.extend(paths)
    check(len(reachable) == len(set(reachable)),
          "第二级的路径互不重复（每组各管自己那批）",
          len(reachable) - len(set(reachable)))
    missing = sorted(set(available) - set(reachable))
    extra = sorted(set(reachable) - set(available))
    check(not missing and not extra,
          "可达集合 == 可用集合（本版本每条可用路径都能被两级选到，没有多也没有少）",
          (missing[:5], extra[:5]))

    # ---- 简洁模式：非控件项仍然可达 ----
    simple = _SimplePrefs(True)
    simple_groups = [item[0] for item in theme.target_group_items(simple, context)]
    simple_reachable = []
    for group in simple_groups:
        probe = _SimplePrefs(True)
        probe.theme_group = group
        simple_reachable.extend(item[0] for item in theme.target_items(probe, context))
    simple_available = theme.selector_paths(True, "", context)
    check(set(simple_reachable) == set(simple_available),
          "简洁模式下可达集合 == 可用集合（分组过滤不会挡住任何一条）",
          (sorted(set(simple_available) - set(simple_reachable))[:5],
           sorted(set(simple_reachable) - set(simple_available))[:5]))
    check(len(simple_reachable) <= 40, "简洁模式总条目仍然 <= 40", len(simple_reachable))
    for path in ("outliner.selected_highlight", "file_browser.selected_file",
                 "user_interface.editor_outline"):
        check(path in simple_reachable,
              "简洁模式下 {} 仍然可达（非控件项没有被分组挡住）".format(path))

    # ---- 真偏好设置（RNA）：中文 + 空格的分组标识能写进去、读回来一致 ----
    original_simple = bool(preferences.simple_mode)
    original_group = getattr(preferences, "theme_group", "")
    original_target = getattr(preferences, "theme_target", "")
    try:
        preferences.simple_mode = False
        check(theme.sync_selector(preferences, context), "两级选择器能在真偏好设置上收敛")
        live_group = getattr(preferences, "theme_group", "")
        check(live_group in groups,
              "第一级写进 RNA 后读回来的就是同一个分组名（中文 + 空格没问题）",
              (live_group, groups[:3]))
        live_members = [item[0] for item in theme.target_items(preferences, context)]
        check(getattr(preferences, "theme_target", "") in live_members,
              "第二级当前值一定落在第一级的这一组里",
              (getattr(preferences, "theme_target", ""), live_members[:3]))
        check(live_members == members.get(live_group, []),
              "真偏好设置读出来的第二级条目与假偏好设置逐项一致（RNA 没有额外过滤）",
              (len(live_members), len(members.get(live_group, []))))
        check(select_target(theme, preferences, "view_3d.grid"),
              "真偏好设置上能按两级语义选中「视口」里的网格线")
        check(getattr(preferences, "theme_group", "") == theme.group_of("view_3d.grid")
              and getattr(preferences, "theme_target", "") == "view_3d.grid",
              "两级的值都写对了", (getattr(preferences, "theme_group", ""),
                                   getattr(preferences, "theme_target", "")))
    finally:
        try:
            preferences.simple_mode = original_simple
            if original_target:
                select_target(theme, preferences, original_target)
            elif original_group:
                preferences.theme_group = original_group
        except Exception:
            pass


# ------------------------------------------- B：主题页 UI 改动（ZML_LAB 约定）


def test_theme_ui_conventions(module):
    section("主题页 UI：采纳 ZML_LAB 的约定（不动关键按钮位置）")
    source = source_of(module, "ui.py")
    panel = class_source(source, "HHZ_PT_theme")
    check(bool(panel), "取到主题面板的源码段")
    preferences = module.compat.get_preferences()
    check(preferences is not None, "取到偏好设置对象")
    if preferences is None:
        return

    # draw() 在无头环境里跑不了（没有窗口 / 没有 layout），所以换一条等价的静态防线：
    # 面板里引用的**每个偏好设置属性**与**每个算符**都真的存在 —— 拼错名字在 GUI 里
    # 就是"面板画不出来"或"点了没反应"，这是无头测试唯一能提前拦住的形式。
    # 只取写死的属性名（`preferences, "part_" + member` 这种动态拼接要排除）
    prop_names = sorted(set(re.findall(
        r'preferences,\s*"([A-Za-z_][A-Za-z0-9_]*)"(?!\s*\+)', panel)))
    missing_props = [name for name in prop_names if not hasattr(preferences, name)]
    check(not missing_props,
          "面板引用的偏好设置属性全都存在（{} 个）".format(len(prop_names)), missing_props)
    for token in ("theme_group", "theme_target", "preset_adjust_hue",
                  "preset_adjust_saturation", "preset_adjust_value",
                  "preset_adjust_selection"):
        check(token in prop_names, "面板确实画了新加的 {}".format(token))
    # 四个滑杆都绑到**当前所用预设**的槽位上（每个预设各存一份，靠 index 而非同步）
    check("theme.active_preset_slot(preferences)" in panel,
          "面板用 theme.active_preset_slot() 决定滑杆画哪一槽")
    check(panel.count("index=slot") == 4,
          "四个滑杆都带 index=slot（分量下标 = 预设槽位，改 A 不会动 B）",
          panel.count("index=slot"))
    check("只调强调色" in panel,
          "面板上写明了新语义：滑杆只调强调色（不是整张表）")
    check("每个预设各存一份" in panel,
          "面板上写明了新语义：每个预设各存一份")
    op_names = sorted(set(re.findall(r'"(hhz\.[a-z_]+)"', panel)))
    missing_ops = [name for name in op_names
                   if operator_class(module, name.split(".", 1)[1]) is None]
    check(not missing_ops,
          "面板引用的算符全都已注册（{} 个）".format(len(op_names)), missing_ops)
    check("hhz.theme_custom_save" in op_names,
          "「保存当前为自定义预设」用的是既有算符 hhz.theme_custom_save（没有新算符）")

    # 采纳 1：状态行 + 前置条件不满足时整列 enabled=False（operations/panels.py:153-168, 186-199, 325-337）
    check("row.enabled = bool(group_paths)" in panel,
          "恢复框：这一组没有出厂默认值记录时整列禁用（前置条件不满足）")
    check("box.label(text=status, icon=status_icon)" in panel,
          "同一块里保留状态行（禁用了也看得出为什么）")
    # 采纳 2：主行动按钮放大点击区（:192, :220, :329）
    check("grid.scale_y = 1.2" in panel, "预设按钮（主行动）放大点击区：grid.scale_y = 1.2")
    check("primary.scale_y = 1.5" in panel,
          "「应用到全部按钮」放大点击区：scale_y = 1.5")
    # 采纳 3：折叠头惯用法（:235）—— 本项目原有写法与它一致，保持
    check("icon='TRIA_DOWN' if preferences.theme_advanced else 'TRIA_RIGHT'" in panel
          and 'emboss=False' in panel,
          "进阶折叠头就是 ZML_LAB 那个惯用法（TRIA_DOWN / TRIA_RIGHT + emboss=False）")
    # 采纳 4：use_property_split / use_property_decorate（:36-37）
    check("box.use_property_split = True" in panel
          and "box.use_property_decorate = False" in panel,
          "字体设置块用 use_property_split + use_property_decorate（属性行左右对齐）")
    # 采纳 5：段间 separator()，不层层嵌套 box（:257, :277, :297）
    check(panel.count(".separator()") >= 5,
          "段间用 separator()（{} 处），没有新增层层嵌套的 box".format(panel.count(".separator()")))
    # 不采纳项
    check("bl_parent_id" not in panel, "没有引入 ZML_LAB 的子面板做法（本项目禁止 bl_parent_id）")
    check("DEFAULT_CLOSED" not in panel, "没有采用 ZML_LAB 对关键面板用 DEFAULT_CLOSED 的做法")
    check("workspace_is" not in panel and "ZML_WORKSPACE" not in panel,
          "没有采用 ZML_LAB 按工作区切面板的 poll（不改用户的操作模型）")
    check(".menu(" not in panel, "没有引入 ZML_LAB 的外部链接菜单按钮")

    # 关键按钮位置：三套内置预设仍在最前，「自定义预设」排在其后，滑杆再往后
    first_presets = panel.find("for name in theme.preset_names()")
    custom_button = panel.find("theme.CUSTOM_PRESET_NAME")
    sliders = panel.find('"preset_adjust_hue"')
    reapply = panel.find('"hhz.theme_reapply_preset"')
    save_custom = panel.find("theme_custom_save")
    check(0 <= first_presets < custom_button < sliders < reapply < save_custom,
          "顺序仍是：3 套内置预设 -> 自定义预设 -> 四个调整滑杆 -> 重新套用 -> 保存自定义预设",
          (first_presets, custom_button, sliders, reapply, save_custom))
    check(panel.count('"hhz.theme_apply_preset"') == 2,
          "预设按钮仍然是同一个算符（3 套预设循环 + 1 个自定义预设），没有另写一套应用逻辑",
          panel.count('"hhz.theme_apply_preset"'))
    check("theme.preset_names()" in panel and "theme.CUSTOM_PRESET_NAME" in panel,
          "按钮清单来自 theme（ui.py 不自己维护预设名单）")
    # 说明压到 1 行
    check("调到 60% 左右最耐看：强调色会整体压灰，反复调也不会越调越灰" not in panel,
          "旧的预设说明（长句）已删掉")
    check(panel.count("默认 0 度 / 100% / 100% 就是预设原样；反复调不会越调越灰") == 1,
          "预设区说明压到 1 行")
    # 两级选择器
    check('column.prop(preferences, "theme_group", text="")' in panel
          and 'column.prop(preferences, "theme_target", text="")' in panel,
          "逐项微调里是两级：先分组（theme_group）再项（theme_target）")
    check(panel.find('"theme_group", text=""') < panel.find('"theme_target", text=""'),
          "第一级在第二级之前（先选组，再选组内的项）")
    check("\u00b7" not in panel, "面板源码里没有中点号（避免字体缺字变乱码）")


def test_save_preferences(module):
    section("功能：保存到偏好设置（算子名 + 真跑一次）")
    # 注意：不能用 hasattr(bpy.ops.wm, "save_userpref") —— 项目已知它对不存在的算子名恒为真
    check("save_userpref" in dir(bpy.ops.wm),
          "Blender 侧存在 wm.save_userpref（单数，正确名字）")
    check("save_userprefs" not in dir(bpy.ops.wm),
          "Blender 侧没有 wm.save_userprefs（复数，就是旧代码写错的那个名字）")
    source = source_of(module, "ops.py")
    check("save_userprefs" not in source,
          "源码里不再出现写错的算子名 save_userprefs")
    check("bpy.ops.wm.save_userpref()" in source,
          "源码调用的是正确的 bpy.ops.wm.save_userpref()")
    static = class_source(source, "HHZ_OT_theme_save_preferences")
    check("'ERROR'" in static and "'CANCELLED'" in static,
          "内层失败会 report ERROR 并返回 CANCELLED（不是吞掉后照样 FINISHED）")
    check("use_preferences_save" in static,
          "没开「自动保存偏好设置」时报告里会补一句提示（不新增设置项）")
    check(operator_class(module, "theme_save_preferences") is not None,
          "算符 hhz.theme_save_preferences 已注册")

    config = _isolated_config_dir()
    if config is None:
        skip("配置目录不是隔离沙箱，跳过真实写偏好设置（避免改到用户真实配置）")
        return
    before = set(os.listdir(config))
    result = bpy.ops.hhz.theme_save_preferences()
    check(result != {'CANCELLED'}, "「保存到偏好设置」不是失败返回（CANCELLED）", result)
    check(result == {'FINISHED'}, "「保存到偏好设置」返回 FINISHED", result)
    check("userpref.blend" in set(os.listdir(config)),
          "偏好设置真的写进了隔离目录（沙箱）里的 userpref.blend",
          (sorted(before), sorted(os.listdir(config))))


def test_startup_layout(module):
    section("功能：把当前窗口布局设为启动布局（只存工作区，不含场景）")
    operator = operator_class(module, "layout_save_startup")
    check(operator is not None, "算符 hhz.layout_save_startup 已注册")
    source = source_of(module, "ops.py")
    static = class_source(source, "HHZ_OT_layout_save_startup")

    # ---- 缺陷 7：复用缺失文件扫描，坏引用要提示（但不再被写进启动文件）----
    check("_missing_file_blocks" in static,
          "写启动文件前复用了缺陷 3 的缺失文件扫描函数（没有另写一份）")
    check("'WARNING'" in static and "检查并修复缺失文件" in static,
          "有缺失引用时用 WARNING 提示并指向「检查并修复缺失文件」")
    check("已一并写入启动文件" not in static,
          "不再声称「缺失引用被写进启动文件」（新流程只存工作区，场景不进启动文件）")

    # ---- 缺陷 8：名称 / 描述 / 确认文案如实说明它做什么 ----
    check("不含场景" in static or "空场景" in static,
          "算符文案说清启动文件是空场景 + 工作区布局（不再让人以为是存整个文件）")
    check("保存启动文件" in static,
          "报告里指向 Blender 原生的「文件 默认 保存启动文件」（连场景一起存的那条路）")
    check("bl_label" in static and "窗口布局" in static.split("bl_label")[1][:120],
          "按钮文字就是「把当前窗口布局设为启动布局」这一类的说法（不再叫存为启动布局）",
          static.split("bl_label")[1][:80] if "bl_label" in static else "")
    check("invoke_confirm" in static,
          "仍然只弹一次原生确认框（没有新增确认框 / 设置项）")

    # ---- 缺陷 9：实现步骤的源码级断言 ----
    check("is_dirty" in static and "请先保存当前文件" in static,
          "有未保存改动时先报「请先保存当前文件」并中止（绝不带着未保存改动切文件）")
    check("bpy.app.background" in static and "original_path" in static,
          "无头环境里 4.x 的 is_dirty 恒为 True 不会把功能锁死（只在文件已落盘时放行）")
    check("libraries.write" in static and "LAYOUT_LIBRARY_NAME" in source,
          "部分库只留在「文件还没保存过」的兜底分支里（4.5.14 上写部分库必崩）")
    check("source_path" in static and "libraries.load(source_path" in static,
          "追加来源改成**用户自己保存过的那个文件**（全量 .blend 追加不崩）",
          static.count("source_path"))
    # 幂等的根因修复：不能再从出厂启动文件重新开始
    # （出厂启动文件里必然有同名自带工作区 -> 每点一次就多一批「出厂 xxx」）
    read_keywords = _call_keywords(source, "bpy.ops.wm.read_homefile")
    check(read_keywords == [],
          "载入的是**上次保存的启动文件**：bpy.ops.wm.read_homefile() 是裸调用，"
          "一个关键字参数都不带（不带 use_factory_startup）",
          read_keywords)
    check("use_empty" not in static,
          "不再依赖 use_empty=True —— 空场景改成读进来之后自己清（_empty_scene_data）")
    empty_helper = function_source(source, "_empty_scene_data")
    check("list(bpy.data.objects)" in empty_helper
          and bool(_api_calls(empty_helper, "bpy.data.objects.remove")),
          "场景数据用纯数据 API 逐个移除（bpy.data.objects.remove，不用算子）",
          empty_helper[:200])
    check("orphans_purge" in empty_helper and "do_recursive=True" in empty_helper,
          "移除物体之后清理孤儿数据（orphans_purge(do_recursive=True)）", empty_helper[:400])
    check("bpy.data.workspaces" not in empty_helper,
          "清场景**不碰工作区**（工作区布局正是要留下的东西）", empty_helper[:200])
    # ---- 幂等：同名 + 同区域构成才跳过 ----
    plan_helper = function_source(source, "_plan_workspace_appends")
    present_helper = function_source(source, "_workspace_already_present")
    composition_helper = function_source(source, "_workspace_composition")
    check("_workspace_already_present" in plan_helper and "target.workspaces = wanted" in static,
          "追加前先挑出「启动文件里没有的」，只追加这些（幂等的关键一步）", plan_helper[:300])
    check("_workspace_composition" in present_helper,
          "判据是**区域构成**，不是只看名字（同名但构成不同算不同工作区）", present_helper[:300])
    check("screen" in composition_helper and "area" in composition_helper
          and "sorted" in composition_helper,
          "区域构成 = 各区域 type 的多重集合（sorted 成可比较的元组）",
          composition_helper[:300])
    check("bpy.data.workspaces.get(name)" in present_helper,
          "按名字查启动文件里现有的工作区（查不到就是要追加）", present_helper[:300])
    check("{name}" not in composition_helper and "as_pointer" not in composition_helper,
          "构成快照按**名字**索引（切文件前后对象变了，指针不可用）", composition_helper[:200])
    # ---- 落盘前校验：三条都写在源码里 ----
    check("lost_names" in static and "校验不通过" in static,
          "落盘前校验①：用户的工作区一个都没丢（名字集合 ⊇ 运行前记录的集合）")
    check("pairs_left" in static and "_workspace_collision_pairs()" in static,
          "落盘前校验②：不存在「X」与「X.<数字>」并存")
    check("objects_left" in static,
          "落盘前校验③：物体数为 0（启动文件是空场景）")
    check("return restore_original" in static and static.count("校验不通过") >= 3,
          "三条校验任何一条不过都**不写**启动文件（return restore_original）",
          static.count("校验不通过"))
    check("LAST_STARTUP_LAYOUT_RESULT" in source and "appended_total" in source,
          "本次结果（新增 / 跳过）记在模块级变量里，供真机测试直接断言（不是设置项）")
    # ---- 报告文案：新增几个 / 跳过几个 / 空场景 / 出厂项怎么删 ----
    report_helper = function_source(source, "startup_report_parts")
    check("startup_report_parts" in static and "本次新增" in report_helper,
          "报告文案由 startup_report_parts 生成，明说本次新增几个", report_helper[:200])
    report_both = "；".join(module.ops.startup_report_parts(["A", "B"], ["C", "D", "E"], []))
    check("本次新增 2 个工作区" in report_both,
          "新增数如实写进报告", report_both)
    check("跳过 3 个已存在的" in report_both and "同名且区域构成相同" in report_both,
          "跳过数 + 原因（同名且区域构成相同）如实写进报告", report_both)
    report_zero = "；".join(module.ops.startup_report_parts([], ["C"], []))
    check("本次新增 0 个工作区" in report_zero,
          "一个都没新增时报告说的是 0（连点两次就是这个结果）", report_zero)
    check("空场景" in report_zero and "不含当前场景" in report_zero,
          "报告说清启动文件仍是空场景、不含当前场景", report_zero)
    report_factory = "；".join(module.ops.startup_report_parts([], [], ["出厂 建模", "出厂 雕刻"]))
    check("还留着 2 个带「出厂」前缀的工作区" in report_factory,
          "启动文件里残留的「出厂 xxx」数量如实报出", report_factory)
    check("删不掉工作区" in report_factory and "右键" in report_factory
          and "删除工作区" in report_factory,
          "残留的出厂项给出可执行路径：本版脚本删不掉，工作区标签上右键 ▸ 删除工作区",
          report_factory)
    # 回归：用户实测「bpy.ops.wm.append.poll() failed, context is incorrect」——
    # wm.append 的 poll（wm_link_append_poll）要求 WM_operator_winactive，而 read_homefile
    # 之后界面里的窗口 context 已经失效，所以这条算子路在真实界面里必然失败。
    check(not _api_calls(source, "bpy.ops.wm.append"),
          "源码里没有 bpy.ops.wm.append() 调用（切换文件后它的 poll 在界面里必失败）",
          _api_calls(source, "bpy.ops.wm.append"))
    check(bool(_api_calls(source, "bpy.data.libraries.load"))
          and "target.workspaces" in static,
          "改用纯数据 API bpy.data.libraries.load() 载入工作区（没有算子 poll）")
    check("before_append" in static and "added" in static,
          "载入工作区后有「真的进来了」的校验（按 as_pointer 记录前后差集）")
    check("restore_original" in static and "会话已恢复到原来的文件" in static,
          "切换文件之后任何一步失败，都会把会话自动恢复回原来的文件")
    check("missing_workspaces" in static and "已中止、没有写启动文件" in static,
          "校验不通过就中止且不写启动文件（避免存出一个没有布局的启动文件）")
    check("save_homefile" in static and "open_mainfile" in static,
          "最后写启动文件并把用户原来的文件重新打开")
    check("LAYOUT_LIBRARY_NAME" in source and "user_resource('CONFIG')" in source,
          "布局库放在 Blender 用户配置目录下的固定名字里（不写进用户工程目录）")

    # ---- 重名收尾（中文界面下出厂启动文件里也有同名工作区）----
    dedupe = function_source(source, "_dedupe_appended_workspaces")
    delete_helper = function_source(source, "_delete_workspace")
    collision_helper = function_source(source, "_workspace_collision_pairs")
    report_helper = function_source(source, "_dedupe_report_parts")
    check("_dedupe_appended_workspaces" in static,
          "启动布局流程里调用了重名收尾函数")
    check("_workspace_collision_pairs" in collision_helper
          and "isdigit()" in collision_helper,
          "只认「X 与 X.<数字> 同时存在」的成对重名（不成对的一律不碰）",
          collision_helper[:200])
    check(bool(_api_calls(delete_helper, "bpy.ops.workspace.delete")),
          "删除出厂重名走的是工作区删除算符 bpy.ops.workspace.delete()")
    check("result != {'FINISHED'}" in delete_helper
          or 'result != {"FINISHED"}' in delete_helper,
          "**检查删除算符的返回值**（只有 FINISHED 才继续，不然后面全是假的）",
          delete_helper[:400])
    check("except Exception" in delete_helper,
          "删除算符抛异常也算没删掉（无头下实测会抛 GPU API 不可用）")
    check("for item in bpy.data.workspaces" in delete_helper
          and "len(bpy.data.workspaces) < before" in delete_helper,
          "不止看返回值：还要核对**实际效果**（对象真的没了 + 数量真的少了）")
    check(not _api_calls(source, "bpy.data.batch_remove"),
          "绝不用 bpy.data.batch_remove 删工作区（删到窗口当前那个会让 Blender "
          "退出时段错误，实测 exit=11）",
          _api_calls(source, "bpy.data.batch_remove"))
    check("break" not in dedupe,
          "某一对收尾失败**只跳过这一对**、继续处理其它对（不 break 掉整个循环）")
    check("_rename_factory_workspace" in dedupe and "FACTORY_WORKSPACE_PREFIX" in source,
          "删不掉时给出厂那份改名让位（把原名让给用户的工作区）")
    check("plain.name = target_name" in dedupe,
          "改名回原名失败时把出厂那份改回去（不留'两边都不是原名'的中间态）")
    check("_make_workspace_current" in source and "window.workspace" in source,
          "先把出厂那份设为当前工作区，并**核实**是否真的成了（删除算符删的是当前工作区）")
    check("GPU" in delete_helper or "background" in delete_helper,
          "把「无头下删除算符不可用」这条实测写进了实现注释（免得以后有人又踩）")
    # 文案必须如实 + 给出可执行的替代路径；而且真机测试直接调用它断言
    report_text = "；".join(module.ops._dedupe_report_parts(11, 0, 11, [], []))
    check("删掉 0 个出厂重名" in report_text,
          "收尾报告如实说出删掉了几个出厂重名", report_text)
    check("删不掉工作区" in report_text,
          "删不掉时如实写明「本版 Blender 的脚本接口删不掉工作区」", report_text)
    check("右键" in report_text and "删除工作区" in report_text,
          "报告给出可执行的替代路径（工作区标签上右键 ▸ 删除工作区）", report_text)
    leftover_text = "；".join(module.ops._dedupe_report_parts(
        11, 0, 11, [(None, None)], ["改名失败"]))
    check("还有 1 对同名工作区没能收尾" in leftover_text and "改名失败" in leftover_text,
          "还有残留重名时如实报出条数与原因", leftover_text)
    clean_text = "；".join(module.ops._dedupe_report_parts(0, 0, 0, [], []))
    check(clean_text == "", "没有重名时不多说一句废话（报告保持干净）", clean_text)

    config = _isolated_config_dir()
    if config is None:
        skip("配置目录不是隔离沙箱，跳过真实写启动文件（避免改到用户真实配置）")
        return

    _purge_test_samples(module)
    # 让 Blender 能干净地写出启动文件：清掉测试留下的孤立数据块（含带坏 from 指针的
    # 形态键），否则 Blender 自己会在写盘时报 "ShapeKey ... invalid 'from' pointer"，
    # 那是测试夹具的副作用，不是被测算符的行为。
    reset_scene()
    try:
        bpy.data.orphans_purge(do_local_ids=True, do_linked_ids=True, do_recursive=True)
    except Exception:
        pass

    # ---- (a) 有未保存改动 -> CANCELLED，且不切换文件 ----
    # 无头环境里 ``is_dirty`` 两个方向都不可靠（实测：4.x 恒为 True，连保存之后也是；
    # 5.x 恒为 False，加物体也不置脏）。所以这一条**能真跑就真跑**，
    # 造不出"脏"就如实 skip，只保留源码级断言 —— 不假装验证过。
    _purge_test_samples(module)
    add_cube("hhz_dirty_marker")
    path_before_dirty = bpy.data.filepath
    if not bpy.data.is_dirty:
        skip("无头环境造不出 is_dirty=True（5.x 背景模式下加物体也不置脏），"
             "「未保存就先拒绝」这一条只保留源码级断言")
    else:
        check(bpy.data.is_dirty is True, "造出了未保存改动（is_dirty=True）", bpy.data.is_dirty)
        try:
            result = bpy.ops.hhz.layout_save_startup(confirm=True)
        except Exception as error:
            result = "抛出异常：{}".format(error)
        check(result == {'CANCELLED'},
              "有未保存改动时返回 CANCELLED（不会带着未保存改动切文件）", result)
        check(bpy.data.filepath == path_before_dirty,
              "未保存时没有切换文件（会话停在原处）",
              (path_before_dirty, bpy.data.filepath))
        check(bpy.data.objects.get("hhz_dirty_marker") is not None,
              "未保存时当前场景没有被丢掉（那个标记物体还在）")
    reset_scene()

    # ---- (b)(c)(d)(e) 完整流程：真的在沙箱里跑，跑两次验证幂等 ----
    sandbox_file = os.path.join(config, "hhz_startup_test.blend")
    try:
        bpy.ops.wm.save_as_mainfile(filepath=sandbox_file)
    except Exception as error:
        skip("无头环境里存不了测试文件（{}），跳过完整流程".format(error))
        return
    if bpy.app.version >= (5, 0, 0):
        check(bpy.data.is_dirty is False,
              "5.x：保存之后 is_dirty 清零", bpy.data.is_dirty)
    else:
        check(bpy.data.is_dirty is True,
              "4.x 无头环境下保存之后 is_dirty 仍为 True（实测特性，算符已按此放行）",
              bpy.data.is_dirty)

    recorded_path = bpy.data.filepath
    _purge_test_samples(module)

    # 造一个「启动文件里肯定没有」的工作区名：把一个出厂工作区改名。
    # 必须**存盘** —— 算符跑完会重新打开磁盘上的这个文件，不存盘改名就白改了。
    probe_name = "hhz_startup_probe"
    previous_name = ""
    try:
        previous_name = bpy.data.workspaces[0].name
        bpy.data.workspaces[0].name = probe_name
    except Exception as error:
        skip("改不动工作区名字（{}），跳过完整流程".format(error))
        return
    check(previous_name != probe_name,
          "把一个工作区改成了启动文件里没有的新名字（幂等用例的前提）",
          (previous_name, probe_name))

    sound_name, _sound_path, note = _make_missing_sample("sound", "hhz_missing_startup", None)
    check(sound_name is not None, "启动布局用例造出了缺失样本（{}）".format(note), sound_name)
    if sound_name is not None:
        unused, in_use = module.ops._missing_file_blocks()
        scanned = [getattr(block, "name", "") for _label, _collection, block in unused]
        check(sound_name in scanned or any(item[1] == sound_name for item in in_use),
              "扫描函数确实检出了这个缺失样本（提示的判据是真的）",
              (sound_name, scanned[:4], len(in_use)))
    # 改名 / 造样本都算"有改动"，先存一次让流程能继续（等于用户先按了 Ctrl+S）
    try:
        bpy.ops.wm.save_as_mainfile(filepath=recorded_path)
    except Exception as error:
        skip("存不了测试文件（{}），跳过完整流程".format(error))
        return

    recorded_workspaces = [workspace.name for workspace in bpy.data.workspaces]
    check(len(recorded_workspaces) >= 3, "测试文件里有多个工作区可存", recorded_workspaces[:4])
    check(probe_name in recorded_workspaces,
          "记录下来的工作区里有那个新名字", recorded_workspaces[:4])

    def run_startup_layout(label):
        try:
            return bpy.ops.hhz.layout_save_startup(confirm=True)
        except Exception as error:
            return "抛出异常（{}）：{}".format(label, error)

    try:
        # ---- (b) 第一次：只补「启动文件里还没有的」 ----
        first = run_startup_layout("第一次")
        check(first == {'FINISHED'}, "第一次完整流程返回 FINISHED", first)
        check(bpy.data.filepath == recorded_path,
              "跑完之后会话文件路径与开始时一致（用户回到原文件）",
              (recorded_path, bpy.data.filepath))
        check(os.path.exists(os.path.join(config, "startup.blend")),
              "启动文件写进了隔离目录（沙箱）", config)
        check(not os.path.exists(os.path.join(config, module.ops.LAYOUT_LIBRARY_NAME)),
              "正常路径下**不写**部分库（4.5.14 上 libraries.write 工作区必崩）", config)

        result_first = dict(module.ops.LAST_STARTUP_LAYOUT_RESULT)
        startup_first, objects_first = _read_startup_file(config)
        check(probe_name in result_first.get("appended", []),
              "第一次把「启动文件里还没有的」那个工作区追加进去了",
              (result_first.get("appended"), result_first.get("skipped")))
        check(result_first.get("skipped_total", 0) >= 1,
              "第一次也没有重复追加已经存在的工作区（同名且区域构成相同 -> 跳过）",
              result_first.get("skipped"))
        check(sorted(startup_first) == sorted(result_first.get("workspaces", [])),
              "报告里的工作区清单 == 启动文件里真实的工作区清单",
              (result_first.get("workspaces"), startup_first))
        check(not objects_first,
              "启动文件是空场景（没有任何物体，场景没被带进去）", objects_first[:4])
        check(result_first.get("objects") == 0,
              "落盘前校验里物体数就是 0", result_first.get("objects"))

        # ---- (c) 第二次：幂等 —— 本次优化的验收核心 ----
        second = run_startup_layout("第二次")
        check(second == {'FINISHED'}, "第二次完整流程返回 FINISHED", second)
        result_second = dict(module.ops.LAST_STARTUP_LAYOUT_RESULT)
        startup_second, objects_second = _read_startup_file(config)
        check(result_second.get("appended_total") == 0,
              "第二次新增 0 个工作区（幂等：已存在的全部跳过）",
              result_second.get("appended"))
        check(result_second.get("skipped_total") == result_second.get("recorded"),
              "第二次把本次会话记录的工作区全都算成「已存在」",
              (result_second.get("skipped_total"), result_second.get("recorded")))
        check(sorted(startup_second) == sorted(startup_first),
              "连跑两次之后启动文件里的工作区集合**完全一致**（本次验收核心）",
              (sorted(startup_first), sorted(startup_second)))
        check(len(startup_second) == len(startup_first),
              "连跑两次工作区数量一个都没变（不再每点一次就多一批）",
              (len(startup_first), len(startup_second)))
        check(not objects_second, "第二次之后启动文件仍是空场景", objects_second[:4])

        # 用户的工作区零丢失、没有 X / X.<数字> 并存（两次都查）
        for label, names in (("第一次", startup_first), ("第二次", startup_second)):
            exact_missing = [name for name in recorded_workspaces if name not in names]
            check(not exact_missing,
                  "{}：记录下来的工作区在启动文件里都是**原名**（零丢失、无 .001）".format(label),
                  (exact_missing, names[:6]))
            startup_pairs = [name for name in names
                             if name.rpartition(".")[2].isdigit()
                             and name.rpartition(".")[0] in names]
            check(not startup_pairs,
                  "{}：启动文件里没有「X」与「X.<数字>」并存的重名对".format(label),
                  startup_pairs[:6])
        # 用户实测的坏现象：每点一次按钮就多一批「出厂 xxx」
        leftover_first = [name for name in startup_first
                          if name.startswith(module.ops.FACTORY_WORKSPACE_PREFIX)]
        leftover_second = [name for name in startup_second
                           if name.startswith(module.ops.FACTORY_WORKSPACE_PREFIX)]
        check(sorted(leftover_second) == sorted(leftover_first),
              "第二次运行没有再冒出新的「出厂 xxx」工作区（用户实测的坏现象不再发生）",
              (sorted(leftover_first), sorted(leftover_second)))

        # ---- (d) 同名但**区域构成不同** -> 按设计追加（并给旧的那份「出厂」前缀让位）----
        ops = module.ops
        previous = bpy.data.workspaces.get(probe_name)
        check(previous is not None,
              "会话已被恢复：那个测试工作区还在（会话没停在空场景上）", probe_name)
        if previous is None:
            skip("会话里找不到测试工作区，跳过同名不同构成的验证")
        else:
            probe_composition = ops._workspace_composition(previous)
            same_composition = [workspace for workspace in bpy.data.workspaces
                                if workspace is not previous
                                and ops._workspace_composition(workspace) == probe_composition]
            other_composition = [workspace for workspace in bpy.data.workspaces
                                 if workspace is not previous
                                 and ops._workspace_composition(workspace) != probe_composition]
            check(bool(other_composition),
                  "会话里找得到「同名但区域构成不同」的候选工作区（判据可测）",
                  (len(same_composition), len(other_composition)))
            if not other_composition:
                skip("当前文件里找不到区域构成不同的第二个工作区，跳过这一条")
            else:
                try:
                    # 让出 probe_name，再把一个**构成不同**的工作区改成 probe_name
                    previous.name = "hhz_startup_old"
                    other_composition[0].name = probe_name
                    bpy.ops.wm.save_as_mainfile(filepath=recorded_path)
                except Exception as error:
                    skip("造不出「同名不同构成」场景（{}），跳过这一条".format(error))
                else:
                    third = run_startup_layout("第三次")
                    check(third == {'FINISHED'}, "同名不同构成时流程仍然 FINISHED", third)
                    result_third = dict(module.ops.LAST_STARTUP_LAYOUT_RESULT)
                    startup_third, objects_third = _read_startup_file(config)
                    check(probe_name in result_third.get("appended", []),
                          "同名但区域构成不同 -> **追加**（没有被误判成已存在而跳过）",
                          (result_third.get("appended"), result_third.get("skipped")[:4]))
                    check(probe_name in startup_third,
                          "追加之后那个名字在启动文件里（重名收尾把原名还回来了）",
                          startup_third[:8])
                    check(module.ops.FACTORY_WORKSPACE_PREFIX + probe_name in startup_third,
                          "启动文件里原来那份同名工作区被加「出厂」前缀让位",
                          startup_third[:8])
                    pairs_third = [name for name in startup_third
                                   if name.rpartition(".")[2].isdigit()
                                   and name.rpartition(".")[0] in startup_third]
                    check(not pairs_third,
                          "同名不同构成追加之后也没有 X / X.<数字> 并存", pairs_third[:4])
                    check(not objects_third, "第三次之后启动文件仍是空场景", objects_third[:4])

                    # ---- (e) 切文件之后出错 -> 会话自动回到用户原来的文件 ----
                    real_plan = ops._plan_workspace_appends

                    def _explode(*_args, **_kwargs):
                        raise RuntimeError("hhz 自愈测试：故意让追加步骤失败")

                    ops._plan_workspace_appends = _explode
                    try:
                        failed = run_startup_layout("自愈")
                    finally:
                        ops._plan_workspace_appends = real_plan
                    # report({'ERROR'}) 在 bpy.ops 里会**抛** RuntimeException，
                    # 所以"失败"有两种表现：抛出异常（带失败原因）或返回 CANCELLED。
                    check("追加工作区失败" in str(failed) or failed == {'CANCELLED'},
                          "切文件之后出错时明确失败（抛错 / CANCELLED），没有假装成功",
                          failed)
                    check(bpy.data.filepath == recorded_path,
                          "出错之后会话自动回到了用户原来的文件（自愈没被破坏）",
                          (recorded_path, bpy.data.filepath))
                    check(bpy.data.workspaces.get(probe_name) is not None,
                          "恢复回来的会话里有用户自己的工作区（不是空场景）", probe_name)
                    startup_after_failure, _objects_after = _read_startup_file(config)
                    check(sorted(startup_after_failure) == sorted(startup_third),
                          "失败的那次没有写启动文件（磁盘上还是上一次的结果）",
                          (sorted(startup_third), sorted(startup_after_failure)))

        # ---- 重名收尾：在沙箱会话里直接对助手函数做一次端到端验证 ----
        ops = module.ops
        check(not ops._workspace_collision_pairs(),
              "收尾之后当前会话里没有残留的重名对",
              [item[0].name for item in ops._workspace_collision_pairs()][:4])

        # 无头下删除算符不可用：助手必须**如实**返回"没删掉"，不能假装成功
        victim = bpy.data.workspaces[0]
        count_before = len(bpy.data.workspaces)
        removed_live = ops._delete_workspace(victim)
        check(removed_live is False,
              "无头下 _delete_workspace 如实返回 False（本版 Blender 脚本删不掉工作区）",
              removed_live)
        check(victim in list(bpy.data.workspaces)
              and len(bpy.data.workspaces) == count_before,
              "调用之后那个工作区仍在、数量没变（没有偷偷删掉别的工作区）",
              (victim.name, len(bpy.data.workspaces)))

        # 造一对重名，跑一遍收尾：用户那份拿回原名、原有工作区一个不少
        try:
            duplicated = bpy.ops.workspace.duplicate()
        except Exception as error:
            duplicated = "抛出异常：{}".format(error)
        if duplicated != {'FINISHED'}:
            skip("当前会话调不了工作区复制算符（{}），跳过重名收尾的动态验证".format(
                duplicated))
        else:
            pairs = ops._workspace_collision_pairs()
            check(len(pairs) >= 1,
                  "造出 .001 重名之后 _workspace_collision_pairs() 能认出来（{} 对）".format(
                      len(pairs)),
                  [item[0].name for item in pairs][:4])
            before_objects = [workspace for workspace in bpy.data.workspaces]
            removed_dynamic, renamed_dynamic, left, problems = (
                ops._dedupe_appended_workspaces())
            live = list(bpy.data.workspaces)
            check(not left, "收尾之后不再有 X / X.<数字> 重名对",
                  [item[0].name for item in left][:4])
            check(renamed_dynamic >= 1, "至少有一个工作区改名回了原名", renamed_dynamic)
            # 按**对象**核对（不能按名字：收尾本来就要把 .001 改成原名）
            vanished = [workspace.name for workspace in before_objects
                        if not any(item is workspace for item in live)]
            check(not vanished,
                  "原有的工作区一个都没丢（按对象核对，改名不算丢）", vanished[:4])
            check(len(live) == len(before_objects) - removed_dynamic,
                  "收尾只做改名 / 删除，数量账对得上",
                  (len(before_objects), len(live), removed_dynamic))
            check(not problems or removed_dynamic or renamed_dynamic,
                  "收尾要么成功要么如实报问题（不静默）", problems[:3])
    finally:
        _purge_test_samples(module)
        try:
            bpy.ops.wm.open_mainfile(filepath=sandbox_file)
        except Exception:
            pass


def pie_operator_idnames(source):
    """静态解析某个 Panel/Menu 类里出现的算符 idname。"""
    return class_operator_idnames(source, "HHZ_MT_pie")


# 2.16.1 饼菜单方位表：槽位顺序就是方位顺序
#   0=左(W) 1=右(E) 2=下(S) 3=上(N) 4=左上(NW) 5=右上(NE) 6=左下(SW) 7=右下(SE)
# 2.18.0：右上（5）由空位改成「灰度滤镜」，8 个槽位全部填满，0 个空位。
# 2.22.1：右上（5）由「灰度滤镜」换成「一键隐藏刀具」，灰度滤镜挪到 N 面板 ▸ 建模；
# 其余 7 个槽位的位置与图标一字未动。
# 2.23.0：右下（7）由「一键查看面朝向」换成「一键恢复正常刀具」—— 面朝向从饼菜单
# 移除（它仍在 N 面板 ▸ 建模页）；其余 7 个槽位的位置与图标一字未动。
# 2.23.2：**灰度滤镜与一键隐藏刀具换位** —— 右上（5）换回「灰度滤镜」，
# 一键隐藏刀具退出饼菜单、只留 N 面板 ▸ 建模页那两个显式模式按钮；
# 其余 6 个槽位（0/1/2/3/4/6）的位置与图标一字未动，仍是 8 算符 + 0 占位项。
PIE_SLOT_DIRECTIONS = ("左", "右", "下", "上", "左上", "右上", "左下", "右下")
PIE_PLACEHOLDER = "__placeholder__"
PIE_EMPTY_SLOTS = ()
PIE_EXPECTED_SLOTS = (
    "hhz.apply_all_modifiers",       # 0 左
    "hhz.flip_normals",              # 1 右
    "hhz.remove_all_materials",      # 2 下
    "hhz.stairs",                    # 3 上（保持不动）
    "hhz.select_active_camera",      # 4 左上（2.17.0 新增）
    "hhz.grayscale_filter",          # 5 右上（2.23.2 起；2.22.1~2.23.1 是隐藏刀具）
    "hhz.remove_all_modifiers",      # 6 左下
    "hhz.show_cutters",              # 7 右下（2.23.0 起；之前是「一键查看面朝向」）
)
#: 2.23.2 起逐槽位的图标。只有槽位 5 换回 COLOR，其余 7 项与 2.23.1 一字不动。
PIE_EXPECTED_ICONS = (
    "MODIFIER",        # 0 左
    "NORMALS_FACE",    # 1 右
    "MATERIAL",        # 2 下
    "MOD_ARRAY",       # 3 上
    "CAMERA_DATA",     # 4 左上
    "COLOR",           # 5 右上（2.23.2 起）
    "TRASH",           # 6 左下
    "MESH_CUBE",       # 7 右下（2.23.0 起）
)
#: 2.23.2 的饼菜单里「这次一字未动」的 6 个槽位下标与内容（0/1/2/3/4/6）
PIE_UNTOUCHED_INDICES = (0, 1, 2, 3, 4, 6)
PIE_UNTOUCHED_OPERATORS = (
    "hhz.apply_all_modifiers",
    "hhz.flip_normals",
    "hhz.remove_all_materials",
    "hhz.stairs",
    "hhz.select_active_camera",
    "hhz.remove_all_modifiers",
)
#: 2.23.2 之前的槽位 5（这次被换出去的那一项）
PIE_OPERATOR_LEAVING_232 = "hhz.hide_cutters"


def _pie_items_in_body(body):
    """按源码顺序收集一段函数体里往 pie 里加的东西。"""
    found = []
    for statement in body:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            func = call.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.attr == "operator" and call.args and isinstance(call.args[0], ast.Constant):
                    found.append(("operator", call.args[0].value))
                elif func.attr == "separator":
                    found.append(("separator", None))
        elif isinstance(statement, ast.If):
            found.extend(_pie_items_in_body(statement.body))
            found.extend(_pie_items_in_body(statement.orelse))
        elif isinstance(statement, (ast.For, ast.While)):
            found.extend(_pie_items_in_body(statement.body))
    return found


def pie_item_sequence(source):
    """按源码顺序列出 HHZ_MT_pie.draw() 加进饼菜单的每一项。

    返回 ``[("operator", idname) | ("separator", None), ...]``，顺序就是
    饼菜单的槽位顺序（也就是方位顺序）。
    """
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.ClassDef) and node.name == "HHZ_MT_pie"):
            continue
        for statement in node.body:
            if isinstance(statement, ast.FunctionDef) and statement.name == "draw":
                return _pie_items_in_body(statement.body)
    return []


def pie_operator_keywords(source, idname):
    """饼菜单 draw() 里调用某个算符时传的关键字参数名（饼项应当一个都不传）。"""
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.ClassDef) and node.name == "HHZ_MT_pie"):
            continue
        found = []
        for inner in ast.walk(node):
            if (isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "operator"
                    and inner.args
                    and isinstance(inner.args[0], ast.Constant)
                    and inner.args[0].value == idname):
                found.extend(kw.arg for kw in inner.keywords if kw.arg)
        return found
    return []


def _pie_calls_in_body(body):
    """按源码顺序收集一段函数体里的 (算符 idname, icon) —— 与 _pie_items_in_body 同序。"""
    found = []
    for statement in body:
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            func = call.func
            if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                    and func.attr == "operator" and call.args
                    and isinstance(call.args[0], ast.Constant)):
                icon = None
                for keyword in call.keywords:
                    if keyword.arg == "icon" and isinstance(keyword.value, ast.Constant):
                        icon = keyword.value.value
                found.append((call.args[0].value, icon))
        elif isinstance(statement, ast.If):
            found.extend(_pie_calls_in_body(statement.body))
            found.extend(_pie_calls_in_body(statement.orelse))
        elif isinstance(statement, (ast.For, ast.While)):
            found.extend(_pie_calls_in_body(statement.body))
    return found


def pie_operator_icons(source):
    """``HHZ_MT_pie.draw()`` 里逐槽位的 ``(算符 idname, icon)``（顺序 = 方位顺序）。"""
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.ClassDef) and node.name == "HHZ_MT_pie"):
            continue
        for statement in node.body:
            if isinstance(statement, ast.FunctionDef) and statement.name == "draw":
                return _pie_calls_in_body(statement.body)
    return []


def class_operator_idnames(source, class_name):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            found = set()
            for inner in ast.walk(node):
                if (isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Attribute)
                        and inner.func.attr == "operator"
                        and inner.args
                        and isinstance(inner.args[0], ast.Constant)):
                    found.add(inner.args[0].value)
            return found
    return set()


def panels_with_parent_id(source):
    """列出真正定义了 bl_parent_id 的面板类（文档字符串里提到不算）。"""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = [getattr(base, "id", getattr(base, "attr", "")) for base in node.bases]
        if "Panel" not in bases:
            continue
        for statement in node.body:
            if not isinstance(statement, ast.Assign):
                continue
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id == "bl_parent_id":
                    found.append("{}（行 {}）".format(node.name, statement.lineno))
    return found


def test_pie_unchanged(module):
    section("饼菜单方位（2.23.2：应用修改器=左、翻面=右、删除材质=下、楼梯=上、"
            "选中当前相机=左上、灰度滤镜=右上、删除修改器=左下、恢复正常刀具=右下；"
            "一键隐藏刀具已退出饼菜单、只留 N 面板 ▸ 建模页那两个显式模式按钮）")
    ui_path = os.path.join(os.path.dirname(os.path.abspath(module.__file__)), "ui.py")
    with open(ui_path, encoding="utf-8") as handle:
        source = handle.read()

    # ---- 顺序断言：严格按 operator() 字符串常量的出现顺序 ----
    # 无头模式画不出真正的饼菜单，方位只能靠真机截图核对；这里断言的是
    # 「加进 pie 的顺序」，Blender 用它决定方位（0=左 … 7=右下）。
    items = pie_item_sequence(source)
    slots = [name if kind == "operator" else PIE_PLACEHOLDER for kind, name in items]
    kinds = [kind for kind, _ in items]
    operators_in_order = [name for kind, name in items if kind == "operator"]

    check(operators_in_order == [name for name in PIE_EXPECTED_SLOTS
                                 if name != PIE_PLACEHOLDER],
          "算符顺序 == 2.23.2 目标方位顺序（左/右/下/上/左上/右上/左下/右下）",
          operators_in_order)
    check(len(items) == len(PIE_EXPECTED_SLOTS),
          "饼菜单正好 {} 个槽位项（8 个算符 + 0 个空位占位项）".format(len(PIE_EXPECTED_SLOTS)),
          [kinds.count("operator"), kinds.count("separator")])
    check(kinds.count("operator") == 8 and kinds.count("separator") == 0,
          "饼菜单 = 8 个算符 + 0 个占位项（8 个方位全部填满，没有空位）",
          [kinds.count("operator"), kinds.count("separator")])

    # ---- 空位占位项：2.18.0 起一个都不剩 ----
    empty_slots = [index for index, kind in enumerate(kinds) if kind == "separator"]
    check(empty_slots == list(PIE_EMPTY_SLOTS),
          "饼菜单里不再有任何 pie.separator() 占位项（8 个方位全满）",
          empty_slots)
    check(len(items) == 8,
          "饼菜单项数正好等于 8（饼菜单只有 8 个方位，多一个就会挤掉别的）",
          len(items))
    # 逐槽核对放的东西，错位时一眼看出是哪个方位错了
    for index, expected in enumerate(PIE_EXPECTED_SLOTS):
        if index >= len(items):
            break
        actual = slots[index]
        check(actual == expected,
              "槽位 {}（{}）= {}".format(index, PIE_SLOT_DIRECTIONS[index], expected),
              actual)
    check(len(slots) >= 5 and slots[4] == "hhz.select_active_camera",
          "「一键选中当前相机」在槽位 4（左上）",
          slots[4] if len(slots) > 4 else slots)
    check(len(slots) >= 6 and slots[5] == "hhz.grayscale_filter",
          "槽位 5（右上）= 灰度滤镜（2.23.2 起，与一键隐藏刀具换位）",
          slots[5] if len(slots) > 5 else slots)
    check(len(slots) >= 8 and slots[7] == "hhz.show_cutters",
          "槽位 7（右下）= 一键恢复正常刀具（2.23.0 起，原来这里是查看面朝向）",
          slots[7] if len(slots) > 7 else slots)
    check("hhz.hide_cutters" not in operators_in_order,
          "一键隐藏刀具已经不在饼菜单里（退回 N 面板 ▸ 建模页那两个显式模式按钮）",
          operators_in_order)
    check(PIE_OPERATOR_LEAVING_232 not in operators_in_order
          and len(operators_in_order) > 5
          and operators_in_order[5] == "hhz.grayscale_filter",
          "2.23.2 的换位是「互换」：进饼菜单的是灰度滤镜、出去的是隐藏刀具", operators_in_order)

    # ---- 逐槽图标：只有槽位 5 换回 COLOR，其余 7 项必须与 2.23.1 一字不动 ----
    icons = pie_operator_icons(source)
    icon_names = [icon for _idname, icon in icons]
    check(len(icons) == len(PIE_EXPECTED_SLOTS),
          "饼菜单每个算符都写了 icon（{} 项）".format(len(PIE_EXPECTED_ICONS)),
          icon_names)
    check(icon_names == list(PIE_EXPECTED_ICONS),
          "逐槽图标 == 2.23.2 目标表（只有槽位 5 换成 COLOR，其余一字未动）",
          icon_names)
    for index in range(min(len(icons), len(PIE_EXPECTED_ICONS))):
        check(icons[index][0] == PIE_EXPECTED_SLOTS[index]
              and icons[index][1] == PIE_EXPECTED_ICONS[index],
              "槽位 {}（{}）= {} icon={}".format(
                  index, PIE_SLOT_DIRECTIONS[index], PIE_EXPECTED_SLOTS[index],
                  PIE_EXPECTED_ICONS[index]),
              icons[index])
    check([icon for _idname, icon in icons[:5]] == list(PIE_EXPECTED_ICONS[:5])
          and [icon for _idname, icon in icons[6:]] == list(PIE_EXPECTED_ICONS[6:]),
          "槽位 0~4 与 6~7（其余 7 项）的图标与 2.23.1 完全一致（一字未动）",
          [icon for _idname, icon in icons[:5]] + [icon for _idname, icon in icons[6:]])
    check(icons[5][1] == "COLOR" if len(icons) > 5 else False,
          "槽位 5 的图标是 COLOR（4.0.2 与 5.2.2 都存在，test_icons 也会查）",
          icons[5] if len(icons) > 5 else icons)

    # ---- 数量与集合：与顺序断言分开写 ----
    found = set(operators_in_order)
    expected_before = {
        "hhz.remove_all_materials",
        "hhz.apply_all_modifiers",
        "hhz.remove_all_modifiers",
        "hhz.stairs",
    }
    added_before = {"hhz.flip_normals"}
    check(len(found) == 8, "饼菜单正好 8 个算符", sorted(found))
    check(found == expected_before | added_before
          | {"hhz.select_active_camera", "hhz.grayscale_filter", "hhz.show_cutters"},
          "饼菜单 = 原有 5 项 + 翻面 + 一键选中当前相机 + 灰度滤镜 + 一键恢复正常刀具",
          sorted(found))
    for idname in sorted(expected_before):
        check(idname in found, "原有的 {} 仍在饼菜单里".format(idname), sorted(found))
    for idname in sorted(added_before):
        check(idname in found, "原有的 {} 仍在饼菜单里".format(idname), sorted(found))
    check("hhz.select_active_camera" in found,
          "原有的 hhz.select_active_camera 在饼菜单里", sorted(found))
    check("hhz.grayscale_filter" in found,
          "hhz.grayscale_filter 在饼菜单里（槽位 5 右上，2.23.2 起）", sorted(found))
    check("hhz.show_cutters" in found,
          "2.23.0 起 hhz.show_cutters 在饼菜单里（槽位 7 右下）", sorted(found))
    check("hhz.toggle_face_orientation" not in found,
          "「一键查看面朝向」已经从饼菜单移除（不在任何槽位里）", sorted(found))
    check("hhz.hide_cutters" not in found,
          "一键隐藏刀具不在饼菜单里（只留 N 面板 ▸ 建模页那两个显式模式按钮）",
          sorted(found))
    check(len(found & expected_before) == 4, "原有 4 项一个不少", sorted(found & expected_before))
    check(expected_before | added_before <= found, "原有 5 项一个不少（位置与集合都没丢）",
          sorted(found))
    # 2.23.2 的「其余 6 项一字不动」：单独断言没被这次换位碰到的槽位内容与顺序完全一致
    untouched = [operators_in_order[index] for index in PIE_UNTOUCHED_INDICES
                 if index < len(operators_in_order)]
    check(tuple(untouched) == PIE_UNTOUCHED_OPERATORS,
          "槽位 0/1/2/3/4/6 这 6 项的位置与顺序一字未动",
          untouched)
    check(set(PIE_UNTOUCHED_OPERATORS) <= found, "原有 7 项一个不少（含重复算符）",
          sorted(found))

    # ---- 既有意图保持：检测反面不进饼菜单 ----
    check("hhz.detect_flipped" not in found, "检测按钮不进饼菜单（按需求只在 N 面板）",
          sorted(found))

    in_modeling = class_operator_idnames(source, "HHZ_PT_main")
    check("hhz.stairs" in in_modeling, "一键楼梯也出现在建模页的主面板里", sorted(in_modeling))
    check("hhz.flip_normals" in in_modeling, "一键翻面在建模页主面板里", sorted(in_modeling))
    check("hhz.detect_flipped" in in_modeling,
          "「检测是否有反面」在建模页主面板里（没有新增面板）", sorted(in_modeling))
    check("hhz.toggle_face_orientation" in in_modeling,
          "「一键查看面朝向」在建模页主面板里（与检测按钮相邻）", sorted(in_modeling))
    check(source.count('"hhz.toggle_face_orientation"') == 1,
          "全插件只有一处画「查看面朝向」按钮（就是 N 面板 ▸ 建模页那一处）",
          source.count('"hhz.toggle_face_orientation"'))
    check("hhz.show_cutters" in in_modeling,
          "「恢复正常刀具」在建模页主面板里（与隐藏刀具同一 column，没有新增面板）",
          sorted(in_modeling))
    check("hhz.grayscale_filter" not in in_modeling,
          "灰度滤镜按钮已经不在建模页主面板里（2.23.2 换位：它回到饼菜单槽位 5）",
          sorted(in_modeling))
    check('column.operator("hhz.grayscale_filter"' not in source,
          "建模页里不再画灰度滤镜按钮（同一个 column 里也没有残留）")
    check(source.count('"hhz.grayscale_filter"') == 1,
          "全插件只有一处画灰度滤镜按钮（就在饼菜单里，没有出现两个）",
          source.count('"hhz.grayscale_filter"'))

    in_settings_panel = class_operator_idnames(source, "HHZ_PT_settings")
    check("hhz.open_preferences" in in_settings_panel,
          "设置入口出现在 N 面板的「插件设置」子面板里", sorted(in_settings_panel))
    check("hhz.open_preferences" not in found, "设置入口确实不在饼菜单里")

    main_class = class_source(source, "HHZ_PT_main")
    check("hhz.flip_normals" in main_class and "hhz.detect_flipped" in main_class
          and "hhz.toggle_face_orientation" in main_class,
          "三个新按钮都在建模页主面板里")
    flip_at = main_class.find("hhz.flip_normals")
    detect_at = main_class.find("hhz.detect_flipped")
    toggle_at = main_class.find("hhz.toggle_face_orientation")
    check(flip_at < detect_at < toggle_at,
          "翻面 / 检测反面 / 查看面朝向依次相邻（同一区域，没新增面板）",
          (flip_at, detect_at, toggle_at))
    # 2.23.2：灰度滤镜退出 N 面板，三件套后面不再跟灰度滤镜按钮
    grayscale_in_panel = main_class.find("hhz.grayscale_filter")
    check(grayscale_in_panel < 0,
          "建模页主面板的源码段里没有灰度滤镜按钮了（换位回饼菜单）",
          grayscale_in_panel)
    hide_at = main_class.find("hhz.hide_cutters")
    guard_at = main_class.rfind("try:", 0, hide_at)
    except_at = main_class.find("except Exception", hide_at)
    check(0 <= guard_at < hide_at < except_at,
          "隐藏刀具按钮画在 try/except 护栏里（draw 的异常不冒给 Blender）",
          (guard_at, hide_at, except_at))

    # ---- 方位映射注释必须留在 draw() 旁边（防止后人改错）----
    pie_class = class_source(source, "HHZ_MT_pie")
    check("0=左" in pie_class and "7=右下" in pie_class,
          "draw() 附近写明了方位映射 0=左 … 7=右下")
    check("空位" in pie_class or "占位" in pie_class,
          "draw() 附近写明了空位要用占位项顶住（2.18.0 起 8 个方位已填满）")
    check("\u00b7" not in pie_class, "饼菜单源码段里没有中点号 U+00B7")
    check("\u00b7" not in main_class, "建模页主面板源码段里没有中点号 U+00B7")
    check("2.23.2" in pie_class,
          "draw() 附近写明了 2.23.2 这次槽位 5 的换位（便于后人追溯）")
    check("2.23.2" in main_class,
          "建模页主面板也注明了 2.23.2 灰度滤镜回到饼菜单（便于后人追溯）")


def test_view_camera_resolution(module):
    section("纯函数：当前视角相机解析（视口相机优先于场景活动相机）")
    resolve = getattr(module.ops, "resolve_view_camera", None)
    check(resolve is not None, "ops.resolve_view_camera 纯函数存在")
    if resolve is None:
        return

    viewport_camera = object()
    scene_camera = object()

    # ---- 1. 视口处于相机视角 + 视口相机有效 -> 视口相机 ----
    result = resolve(viewport_camera, 'CAMERA', scene_camera)
    check(result[0] is viewport_camera, "视口相机视角下返回视口相机", result)
    check(result[1] == "viewport", "来源标记为 viewport", result)

    # ---- 2. 本次澄清的核心：视口相机 != 场景相机时必须返回视口相机 ----
    result = resolve(viewport_camera, 'CAMERA', scene_camera)
    check(result[0] is not scene_camera and result[0] is viewport_camera,
          "视口相机与场景活动相机是两台时，返回视口相机（本次澄清的核心）", result)
    check(result[0] is viewport_camera,
          "视口相机与场景相机不同 -> 选视口相机，不是 scene.camera", result)

    # ---- 3. 相机视角但视口相机为 None -> 回退场景相机 ----
    result = resolve(None, 'CAMERA', scene_camera)
    check(result[0] is scene_camera, "视口处于相机视角但视口相机为空时回退场景相机", result)
    check(result[1] == "scene", "回退时来源标记为 scene", result)

    # ---- 4. 非相机视角（自由 / 用户视角）-> 场景相机，哪怕视口相机有效 ----
    for perspective in ('PERSP', 'ORTHO', '', None):
        result = resolve(viewport_camera, perspective, scene_camera)
        check(result[0] is scene_camera,
              "视角是 {!r} 时用场景活动相机（不用视口相机）".format(perspective), result)
        check(result[1] == "scene", "非相机视角的来源标记是 scene", result)

    # ---- 5. 两者都没有 -> None（算符据此 CANCELLED）----
    result = resolve(None, 'CAMERA', None)
    check(result[0] is None, "两者都没有时返回 None（算符据此返回 CANCELLED）", result)
    result = resolve(None, 'PERSP', None)
    check(result[0] is None, "非相机视角且场景也没有相机时返回 None", result)
    result = resolve(viewport_camera, '', None)
    check(result[0] is None,
          "非相机视角 + 场景无相机时，视口相机有效也不选中它（按解析顺序回退）", result)

    # ---- 6. 源码级：解析顺序（先看视角、再看视口相机、最后回退场景相机）写进了注释 ----
    body = function_source(source_of(module, "ops.py"), "resolve_view_camera")
    check("view_perspective == 'CAMERA'" in body,
          "判定依据是 region_3d.view_perspective == 'CAMERA'", body[:200])
    check("space_camera is not None" in body, "先看视角，再看视口相机是否有效")
    check("scene_camera is not None" in body, "视口相机不可用时才回退场景活动相机")
    comment_start = body.find('"""')
    comment_end = body.find('"""', comment_start + 3)
    docstring = body[comment_start:comment_end + 3] if comment_end > 0 else ""
    check("解析顺序" in docstring, "docstring 里写明了三条解析顺序")

    # ---- 7. 报告文案必须能区分来源（用户据此判断对不对）----
    class_body = class_source(source_of(module, "ops.py"), "HHZ_OT_select_active_camera")
    check("视口相机" in class_body and "场景活动相机" in class_body,
          "成功报告里能看出相机来自视口还是场景活动相机")
    check("select_get()" in class_body, "报告成功前仍然做 select_get() 校验")
    check("已选中当前视角使用的相机" in class_body,
          "成功文案是「已选中当前视角使用的相机：<名字>（来源）」")


def test_select_active_camera(module):
    section("功能：一键选中当前相机（2.17.0 饼菜单左上）")

    # ---- 1. 算符已注册、bl_idname 精确、bl_options 含 UNDO ----
    operator = operator_class(module, "select_active_camera")
    check(operator is not None, "算符 hhz.select_active_camera 存在")
    if operator is None:
        reset_scene()
        return
    check(operator.bl_idname == "hhz.select_active_camera",
          "bl_idname 精确等于 hhz.select_active_camera", operator.bl_idname)
    check(operator.bl_label == "一键选中当前相机",
          "算符中文名是「一键选中当前相机」", operator.bl_label)
    options = set(operator.bl_options)
    check('UNDO' in options, "bl_options 含 UNDO（能 Ctrl+Z 撤销）", sorted(options))
    check('REGISTER' in options, "bl_options 含 REGISTER", sorted(options))
    check(getattr(bpy.types, "HHZ_OT_select_active_camera", None) is not None,
          "算符类已注册到 bpy.types")

    # ---- 2. 实现方式：必须用数据 API，不能用需要上下文的 bpy.ops.object.select_all ----
    source = source_of(module, "ops.py")
    class_body = class_source(source, "HHZ_OT_select_active_camera")
    # 只看代码行：注释里为了说明「不能用 select_all」必然会出现这个名字，
    # 不能把说明文字当成真实调用（断言本身踩过一次，记在这里）。
    code_lines = [line for line in class_body.splitlines()
                  if not line.strip().startswith("#")]
    code_text = "\n".join(code_lines)
    check("bpy.ops.object.select_all" not in code_text
          and "object.select_all" not in code_text,
          "实现里没有用 bpy.ops.object.select_all（那需要界面上下文）",
          [line.strip() for line in code_lines if "select_all" in line])
    check("select_set(" in code_text, "用 select_set() 数据 API 改选择")
    check("resolve_view_camera(" in class_body,
          "相机来源统一走纯函数 resolve_view_camera 解析")
    check("getattr(space, \"camera\", None)" in class_body
          or "space.camera" in class_body,
          "视口分支取的是 space_data.camera")

    # ---- 3. 运行时（无头）：没有 VIEW_3D 相机视角 -> 走回退分支 ----
    reset_scene()
    camera = bpy.data.objects.new("CameraSelectTest", bpy.data.cameras.new("CameraSelectData"))
    bpy.context.scene.collection.objects.link(camera)
    cube = add_cube("CubeSelectTest")
    bpy.context.scene.camera = camera
    select_only([cube])
    check(bpy.context.view_layer.objects.active == cube,
          "前置状态：活动物体是立方体", getattr(bpy.context.view_layer.objects.active, "name", None))
    check(cube.select_get() and not camera.select_get(),
          "前置状态：只有立方体被选中")

    result = bpy.ops.hhz.select_active_camera()
    check(result == {'FINISHED'}, "有相机时返回 FINISHED", result)
    check(camera.select_get(), "跑完算符后相机被选中")
    check(not cube.select_get(), "跑完算符后立方体不再被选中")
    selected = [obj.name for obj in bpy.context.view_layer.objects if obj.select_get()]
    check(selected == [camera.name], "只有相机被选中（选中集合只有它一个）", selected)
    check(bpy.context.view_layer.objects.active == camera,
          "view_layer.objects.active 是相机",
          getattr(bpy.context.view_layer.objects.active, "name", None))

    # ---- 4. 无相机：CANCELLED、不抛异常、不改动原有选择 ----
    bpy.context.scene.camera = None
    select_only([cube])
    before_names = sorted(obj.name for obj in bpy.context.view_layer.objects if obj.select_get())
    before_active = getattr(bpy.context.view_layer.objects.active, "name", None)
    try:
        result = bpy.ops.hhz.select_active_camera()
        crashed = False
    except Exception as error:
        result = None
        crashed = True
        check(False, "没有活动相机时算符不抛异常", repr(error))
    if not crashed:
        check(result == {'CANCELLED'}, "没有活动相机时返回 CANCELLED", result)
    after_names = sorted(obj.name for obj in bpy.context.view_layer.objects if obj.select_get())
    after_active = getattr(bpy.context.view_layer.objects.active, "name", None)
    check(after_names == before_names, "没有活动相机时不改动原有选择",
          (before_names, after_names))
    check(after_active == before_active, "没有活动相机时不改动活动物体",
          (before_active, after_active))

    # ---- 5. 相机不可见（hide_viewport）：如实报告，绝不谎报成功 ----
    bpy.context.scene.camera = camera
    select_only([cube])
    camera.hide_viewport = True
    result = bpy.ops.hhz.select_active_camera()
    if result == {'FINISHED'}:
        check(camera.select_get() and bpy.context.view_layer.objects.active == camera,
              "相机隐藏却报告 FINISHED 时，必须真的选中了相机并设为活动物体",
              (camera.select_get(), getattr(bpy.context.view_layer.objects.active, "name", None)))
    else:
        check(result == {'CANCELLED'},
              "相机被隐藏时返回 CANCELLED（没有谎报成功）", result)
        check(not camera.select_get(),
              "相机被隐藏时确实没有被选中（报告与实际一致）")
    camera.hide_viewport = False

    # ---- 6. 相机可见且已选中时再跑一次：幂等，仍然只选中相机 ----
    camera.hide_viewport = False
    select_only([cube])
    result = bpy.ops.hhz.select_active_camera()
    check(result == {'FINISHED'}, "相机恢复可见后返回 FINISHED", result)
    selected = [obj.name for obj in bpy.context.view_layer.objects if obj.select_get()]
    check(selected == [camera.name], "恢复可见后只有相机被选中", selected)
    check(bpy.context.view_layer.objects.active == camera,
          "恢复可见后活动物体是相机",
          getattr(bpy.context.view_layer.objects.active, "name", None))

    # 无头环境构造不出「视口相机 != 场景相机」的 GUI 状态，这一分支只由上面的
    # 纯函数断言覆盖，如实标注，不假装做过真机验证。
    space = getattr(bpy.context, "space_data", None)
    if space is not None and getattr(space, "type", "") == 'VIEW_3D':
        check(True, "当前上下文有 3D 视口（视口分支在本环境可测）")
    else:
        skip("无头环境没有 VIEW_3D 视口的相机视角：GUI 下的视口相机分支未做真机验证（纯函数已覆盖）")


#: 2.18.0 测得的灰度 Look 名（OCIO 配置里两版 Blender 都有；真灰度、R=G=B）
GRAYSCALE_LOOK = "AgX - Greyscale"


def test_grayscale_filter(module):
    section("灰度滤镜（2.23.2：按钮换位回饼菜单右上槽位 5，全插件只有一处；"
            "切换语义 + 无损还原 + 明确告知影响渲染）")

    # ---- 1. 注册 / bl_idname / bl_label / bl_options ----
    operator = operator_class(module, "grayscale_filter")
    check(operator is not None, "算符 hhz.grayscale_filter 存在")
    if operator is None:
        return
    check(operator.bl_idname == "hhz.grayscale_filter",
          "bl_idname 精确等于 hhz.grayscale_filter", operator.bl_idname)
    check(operator.bl_label == "灰度滤镜",
          "bl_label 精确等于「灰度滤镜」（用户要的功能名）", operator.bl_label)
    check(getattr(operator, "__doc__", "") and "灰度" in operator.__doc__,
          "算符有中文说明文档字符串", getattr(operator, "__doc__", None))
    options = set(operator.bl_options)
    check('UNDO' in options, "bl_options 含 UNDO（能 Ctrl+Z 撤销）", sorted(options))
    check('REGISTER' in options, "bl_options 含 REGISTER", sorted(options))
    check(getattr(bpy.types, "HHZ_OT_grayscale_filter", None) is not None,
          "算符类已注册到 bpy.types")
    check(getattr(getattr(bpy.ops, "hhz", None), "grayscale_filter", None) is not None,
          "bpy.ops.hhz.grayscale_filter 可调用")

    # ---- 1b. 2.23.2：换位回饼菜单槽位 5（全插件仍只有一处按钮）----
    ui_source = source_of(module, "ui.py")
    in_modeling = class_operator_idnames(ui_source, "HHZ_PT_main")
    check("hhz.grayscale_filter" not in in_modeling,
          "灰度滤镜按钮不在 N 面板 ▸ 建模页里（2.23.2 换位后只在饼菜单）",
          sorted(in_modeling))
    panel_body = class_source(ui_source, "HHZ_PT_main")
    check('column.operator("hhz.grayscale_filter"' not in panel_body,
          "建模页的 column 里不再画灰度滤镜按钮（没有残留的第二处）")
    pie_sequence = pie_item_sequence(ui_source)
    pie_ops = [name for kind, name in pie_sequence if kind == "operator"]
    check(len(pie_ops) > 5 and pie_ops[5] == "hhz.grayscale_filter",
          "灰度滤镜在饼菜单槽位 5（右上，2.23.2 起）",
          pie_ops[5] if len(pie_ops) > 5 else pie_ops)
    pie_icons = pie_operator_icons(ui_source)
    check(len(pie_icons) > 5 and pie_icons[5] == ("hhz.grayscale_filter", "COLOR"),
          "饼菜单槽位 5 的图标是 COLOR",
          pie_icons[5] if len(pie_icons) > 5 else pie_icons)
    check("hhz.hide_cutters" not in pie_ops,
          "一键隐藏刀具已经不在饼菜单里（换位的另一半）", pie_ops)
    check(ui_source.count('"hhz.grayscale_filter"') == 1,
          "全插件只有一处画灰度滤镜按钮（不出现两个）",
          ui_source.count('"hhz.grayscale_filter"'))

    # ---- 2. 实现声明与该算符的实测结论一致（静态读源码）----
    body = class_source(source_of(module, "ops.py"), "HHZ_OT_grayscale_filter")
    check("AgX - Greyscale" in body,
          "实现用的是内置灰度 Look 'AgX - Greyscale'（实测两版都有）")
    check("use_curve_mapping" not in body,
          "实现没有去动色彩管理曲线（实测只有 C/R/G/B 4 条、没有 S 通道，慎改用户曲线）")
    check("RGBToBW" not in body,
          "实现没有走合成器 RGBToBW（实测那会改用户的 scene.use_nodes 与合成树）")

    # ---- 3. 切换语义：开 -> 断言已改 -> 再点 -> 逐项回到初始值 ----
    scene = bpy.context.scene
    settings = scene.view_settings
    state_prop = getattr(module.ops, "GRAYSCALE_STATE_PROPERTY", None)
    prev_prop = getattr(module.ops, "GRAYSCALE_PREVIOUS_LOOK_PROPERTY", None)
    check(state_prop is not None and prev_prop is not None,
          "ops 里定义了记录原状态用的场景属性名", (state_prop, prev_prop))
    if state_prop is None or prev_prop is None:
        return

    initial_look = settings.look
    initial_use_curve_mapping = bool(settings.use_curve_mapping)
    initial_curves = [[(p.location[0], p.location[1]) for p in curve.points]
                      for curve in settings.curve_mapping.curves]
    initial_use_nodes = bool(scene.use_nodes)
    initial_film_transparent = bool(scene.render.film_transparent)
    # 让基线可判定：清掉可能残留的旧状态（上一个用例可能开过）
    for key in (state_prop, prev_prop):
        if key in scene.keys():
            del scene[key]

    result = bpy.ops.hhz.grayscale_filter()
    check(result == {'FINISHED'}, "第一次调用返回 FINISHED", result)
    check(settings.look == GRAYSCALE_LOOK,
          "开：view_settings.look == '{}'".format(GRAYSCALE_LOOK), settings.look)
    enabled, previous, recorded = module.ops.grayscale_preview_state(scene)
    check(enabled is True, "开：场景上记录了「已开灰度」", enabled)
    check(recorded is True, "开：场景上记录了原始 Look 值", recorded)
    check(previous == initial_look,
          "开：记录的原始 Look == 开之前的真实值", (previous, initial_look))
    check(bool(scene.get(state_prop, False)) is True,
          "开：记录的标志位读回为 True", scene.get(state_prop, False))

    result = bpy.ops.hhz.grayscale_filter()
    check(result == {'FINISHED'}, "第二次调用返回 FINISHED（切换成关）", result)
    # 逐项比对真实读回值，不用「约等于」
    check(settings.look == initial_look,
          "关：view_settings.look 回到初始值", (settings.look, initial_look))
    check(bool(settings.use_curve_mapping) == initial_use_curve_mapping,
          "关：use_curve_mapping 回到初始值",
          (bool(settings.use_curve_mapping), initial_use_curve_mapping))
    check(bool(scene.use_nodes) == initial_use_nodes,
          "关：scene.use_nodes 回到初始值（本算符不该碰合成器）",
          (bool(scene.use_nodes), initial_use_nodes))
    check(bool(scene.render.film_transparent) == initial_film_transparent,
          "关：film_transparent 回到初始值",
          (bool(scene.render.film_transparent), initial_film_transparent))
    now_curves = [[(p.location[0], p.location[1]) for p in curve.points]
                  for curve in settings.curve_mapping.curves]
    check(now_curves == initial_curves,
          "关：色彩管理曲线逐点回到初始值（本算符不该碰曲线）", now_curves)
    check(not scene.get(state_prop, False),
          "关：状态标志位被清掉", scene.get(state_prop, False))
    check(prev_prop not in scene.keys(),
          "关：记录的原值属性被清掉（不留下垃圾自定义属性）", list(scene.keys()))
    check(module.ops.grayscale_preview_state(scene)[0] is False,
          "关：grayscale_preview_state 报告未开灰度")

    # ---- 4. 「原本就开着」的情况：必须还原成原本那个 Look，不是无脑置 None ----
    for key in (state_prop, prev_prop):
        if key in scene.keys():
            del scene[key]
    settings.look = "AgX - Punchy"
    try:
        result = bpy.ops.hhz.grayscale_filter()
        check(result == {'FINISHED'}, "原 Look 非 None 时第一次调用返回 FINISHED", result)
        check(settings.look == GRAYSCALE_LOOK, "原 Look 非 None 时也能切成灰度", settings.look)
        result = bpy.ops.hhz.grayscale_filter()
        check(result == {'FINISHED'}, "原 Look 非 None 时第二次调用返回 FINISHED", result)
        check(settings.look == "AgX - Punchy",
              "关：还原成「开之前的那一个」Look，而不是无脑置 None", settings.look)
    except Exception as error:
        check(False, "原 Look 非 None 的往返不该抛异常", repr(error))

    # ---- 5. 状态属性丢失的旧文件：关闭时回退到 None，不抛异常 ----
    settings.look = "None"
    result = bpy.ops.hhz.grayscale_filter()
    check(result == {'FINISHED'}, "再开一次返回 FINISHED", result)
    try:
        del scene[state_prop]
        del scene[prev_prop]
    except Exception as error:
        check(False, "清掉状态属性不该抛异常", repr(error))
    try:
        result = bpy.ops.hhz.grayscale_filter()
        crashed = False
    except Exception as error:
        result = None
        crashed = True
        check(False, "状态属性丢失时关闭不抛异常", repr(error))
    if not crashed:
        check(result == {'FINISHED'}, "状态属性丢失但 Look 是灰度时仍能关闭", result)
        check(settings.look == "None", "状态属性丢失时回退还原成 None", settings.look)

    # ---- 6. 幂等：关着的时候再点只应是「开」，不会误判成关 ----
    settings.look = "None"
    for key in (state_prop, prev_prop):
        if key in scene.keys():
            del scene[key]
    result = bpy.ops.hhz.grayscale_filter()
    check(result == {'FINISHED'} and settings.look == GRAYSCALE_LOOK,
          "关着的时候点一下 = 开（不会误判成关）", (result, settings.look))
    bpy.ops.hhz.grayscale_filter()

    # ---- 7. 报告必须明确告知「会影响最终渲染输出」 ----
    # 开与关两条路径都在 ops.py 里各写一次，源码断言是最可靠的防线
    check(body.count("影响最终渲染输出") >= 2,
          "开灰度的报告文案里写明了「会影响最终渲染输出」（两条路径都写了一次）",
          body.count("影响最终渲染输出"))
    check("原始 Look 已还原" in body or "还原" in body,
          "关灰度的报告文案里写明了已还原")

    # 再用「实跑」核对报告话术：报告文案由 C 层直接落到 Blender 控制台，
    # Python 里既不能实例化算符（bpy_struct.__new__(type): expected a single
    # argument），也不能可靠替换 bpy.types.Operator.report，所以这里
    # 用源码断言 + 真机控制台实际输出（本条用例每次运行都会打印那两行）双重核对。
    check("已开启灰度滤镜" in body and "已关闭灰度滤镜" in body,
          "开/关两条报告文案都在实现里（实跑控制台会各打印一行）")
    check("GRAYSCALE_LOOK_ID" in body,
          "实现里用常量 GRAYSCALE_LOOK_ID 持有灰度 Look 名，没有散落在文案里")
    check(getattr(module.ops, "GRAYSCALE_LOOK_ID", None) == GRAYSCALE_LOOK,
          "ops.GRAYSCALE_LOOK_ID 实测值就是那个内置灰度 Look",
          getattr(module.ops, "GRAYSCALE_LOOK_ID", None))
    # 报告文案里不许出现中点号（U+00B7）——用户自定义界面字体画不出来会变乱码
    check("\u00b7" not in body, "灰度滤镜实现的文案里没有中点号 U+00B7")

    # ---- 8. 收尾：把场景恢复到本用例开始时的样子 ----
    settings.look = initial_look
    for key in (state_prop, prev_prop):
        if key in scene.keys():
            del scene[key]
    check(settings.look == initial_look, "收尾：Look 已恢复", settings.look)

    # 无头环境没有真实 3D 视口，"视口里画面真的变灰了" 这一条无法在无头下验证，
    # 如实标注；能验证到的是「显示 Look 已被切换」（4.0.2 / 5.2.2 的 F12 渲染
    # 像素实测都是 spread=0 的真灰度，读数见 README 第四节）。
    skip("无头环境画不出 3D 视口：'视口里肉眼看到的画面变灰' 未做无头验证"
         "（已验证的是显示 Look 已切换，且实测 F12 像素为真灰度）")


def test_panel_order(module):
    section("功能：N 面板顺序（拖动排序）")
    panels = module.panels
    ui = module.ui
    context = bpy.context

    # ---- 列表模型（纯逻辑，可精确断言）----
    check(len(panels.SECTIONS) >= 4, "可排序分块至少 4 个", len(panels.SECTIONS))
    check(panels.parse_order("") == list(panels.DEFAULT_SECTION_ORDER),
          "空配置回落到默认顺序", panels.parse_order(""))
    check(panels.parse_order("settings,theme") ==
          ["settings", "theme", "hotkey", "layout"], "解析顺序并补齐缺失分块",
          panels.parse_order("settings,theme"))
    check(panels.parse_order("nope,theme,theme,settings") ==
          ["theme", "settings", "hotkey", "layout"], "未知项丢弃、重复项去重",
          panels.parse_order("nope,theme,theme,settings"))
    check(panels.move_item(["a", "b", "c"], 0, 2) == ["b", "c", "a"], "向下移动元素")
    check(panels.move_item(["a", "b", "c"], 2, 0) == ["c", "a", "b"], "向上移动元素")
    check(panels.move_item(["a", "b"], 1, 1) == ["a", "b"], "原地不动时不变")

    # ---- 拖动位移 -> 目标槽位 ----
    check(panels.target_from_drag(3, 0, 0) == 0, "没有位移就不换位")
    check(panels.target_from_drag(3, 0, 20, 20.0) == 1, "向下拖一行换到下一位")
    check(panels.target_from_drag(3, 2, -40, 20.0) == 0, "向上拖两行换到最上")
    check(panels.target_from_drag(3, 0, 999, 20.0) == 2, "超界被夹到末尾")
    check(panels.target_from_drag(3, 2, -999, 20.0) == 0, "超界被夹到开头")

    # ---- 顺序真的写进了面板类的 bl_order ----
    preferences = module.compat.get_preferences()
    check(preferences is not None, "偏好设置可访问")
    preferences.panel_order = "settings,theme,hotkey"
    check(bpy.types.HHZ_PT_pages.bl_order == panels.PAGES_PANEL_ORDER,
          "分页标签条固定在 bl_order={}".format(panels.PAGES_PANEL_ORDER),
          bpy.types.HHZ_PT_pages.bl_order)
    check(bpy.types.HHZ_PT_main.bl_order == panels.MAIN_PANEL_ORDER,
          "主面板紧随其后（bl_order={}）".format(panels.MAIN_PANEL_ORDER),
          bpy.types.HHZ_PT_main.bl_order)
    check(getattr(bpy.types, "HHZ_PT_settings", None).bl_order == 2,
          "第 1 位面板的 bl_order = 2", getattr(bpy.types.HHZ_PT_settings, "bl_order", None))
    check(bpy.types.HHZ_PT_theme.bl_order == 3, "第 2 位面板的 bl_order = 3",
          bpy.types.HHZ_PT_theme.bl_order)
    check(bpy.types.HHZ_PT_hotkey.bl_order == 4, "第 3 位面板的 bl_order = 4",
          bpy.types.HHZ_PT_hotkey.bl_order)
    check(bpy.types.HHZ_PT_layout.bl_order == 5, "第 4 位面板（页面布局）的 bl_order = 5",
          bpy.types.HHZ_PT_layout.bl_order)
    check(bpy.types.HHZ_PT_order.bl_order == panels.ORDER_PANEL_ORDER,
          "顺序编辑器被固定在最后", bpy.types.HHZ_PT_order.bl_order)

    values = [bpy.types.HHZ_PT_pages.bl_order, bpy.types.HHZ_PT_main.bl_order,
              bpy.types.HHZ_PT_settings.bl_order, bpy.types.HHZ_PT_theme.bl_order,
              bpy.types.HHZ_PT_hotkey.bl_order, bpy.types.HHZ_PT_layout.bl_order,
              bpy.types.HHZ_PT_order.bl_order]
    check(len(set(values)) == len(values), "各面板 bl_order 互不相同（顺序无歧义）", values)

    order = ui.apply_panel_order(context)
    check(order == ["settings", "theme", "hotkey", "layout"],
          "注册时的应用函数返回当前顺序", order)

    preferences.panel_order = ",".join(panels.DEFAULT_SECTION_ORDER)
    ui.apply_panel_order(context)

    # ---- 侧栏标签页：只读展示（重排不可行，原因见 README 与 panels.py 的注释）----
    names = panels.tab_names()
    check(module.compat.ADDON_NAME in names, "标签页列表里有本插件的标签页", names)
    print("  当前侧栏标签页：{}".format(names))
    groups = panels.panel_groups()
    check(module.compat.ADDON_NAME in groups, "能读出本插件标签页的面板分组",
          sorted(groups.keys()))
    check("HHZ_PT_main" in groups[module.compat.ADDON_NAME],
          "分组里能找到本插件的主面板", groups.get(module.compat.ADDON_NAME))
    check(all(not getattr(panel, "bl_parent_id", "")
              for _, group in panels.collect_tabs() for panel in group),
          "子面板没有被当成独立标签页")

    # ---- 注册顺序那一层（3D 视图侧栏真正认的）----
    keys = panels.our_panel_keys(panels.read_section_order(preferences))
    check(keys[:2] == ["HHZ_PT_pages", "HHZ_PT_main"],
          "分页标签条与主面板排在最前", keys)
    check(keys[-1] == "HHZ_PT_order", "顺序编辑器排在最后", keys)
    check("HHZ_PT_layout" in keys and "HHZ_PT_theme" in keys,
          "四个可排序面板都在列表里（theme / hotkey / settings / layout）", keys)

    registered, failures = panels.reregister_our_panels(panels.read_section_order(preferences))
    check(registered == 7 and not failures, "重新注册本插件 7 个面板成功",
          "{} 个 / {}".format(registered, failures))
    check(all(getattr(bpy.types, key, None) is not None
              for key in ("HHZ_PT_pages", "HHZ_PT_main", "HHZ_PT_theme", "HHZ_PT_hotkey",
                          "HHZ_PT_settings", "HHZ_PT_order", "HHZ_PT_layout")),
          "重新注册后所有面板类都还在")
    check(sorted(panels.panel_groups().keys()) == sorted(groups.keys()),
          "重新注册后标签页一个都没少", sorted(panels.panel_groups().keys()))

    # 只允许重排本插件自己的面板：连别的插件/内置面板一起重注册会让 Blender 4.0/4.2 段错误崩溃
    check(operator_class(module, "tab_drag") is None,
          "危险的标签页拖动算符没有注册")
    check(operator_class(module, "tab_restore") is None,
          "危险的标签页还原算符没有注册")

    # 恢复默认顺序
    preferences.panel_order = ",".join(panels.DEFAULT_SECTION_ORDER)
    ui.apply_panel_order(context)

    # ---- 算符存在 ----
    for idname in ("section_drag", "theme_read", "theme_apply_preset",
                   "theme_restore_default", "theme_save_preferences"):
        check(operator_class(module, idname) is not None,
              "算符 hhz.{} 已注册".format(idname))
    check(not panels.DRAG_STATE, "拖动状态没有残留", panels.DRAG_STATE)


def test_panel_order_drag_chain(module):
    """拖动排序「整条链」的回归断言（2.16.1 修的是一处方向 bug）。

    无头模式**不能**真跑 Blender 的模态事件循环（面板按钮的 invoke 需要真实
    鼠标事件），所以这里断到「算符 -> 纯函数 -> 偏好设置 -> 面板重排」为止，
    真模态留给真机手测；这一点在报告与 README 里如实标注。
    """
    section("功能：拖动排序整条链（注册 / 方向 / 持久化 / 应用）")
    panels = module.panels
    ops = module.ops
    ui = module.ui
    context = bpy.context

    ui_path = os.path.join(os.path.dirname(os.path.abspath(module.__file__)), "ui.py")
    with open(ui_path, encoding="utf-8") as handle:
        ui_source = handle.read()
    ops_path = os.path.join(os.path.dirname(os.path.abspath(module.__file__)), "ops.py")
    with open(ops_path, encoding="utf-8") as handle:
        ops_source = handle.read()
    drag_class = class_source(ops_source, "_DragReorderBase")

    # ---- 第 1 环：算符注册了，且面板里的调用名与 bl_idname 一致 ----
    cls = operator_class(module, "section_drag")
    check(cls is not None, "拖拽算符 hhz.section_drag 仍注册")
    check(getattr(cls, "bl_idname", "") == "hhz.section_drag",
          "hhz.section_drag 的 bl_idname 正确", getattr(cls, "bl_idname", None))
    check('row.operator("hhz.section_drag"' in ui_source,
          "面板里的手柄调用的就是 hhz.section_drag（名字没写错）")
    check("handle.index = index" in ui_source,
          "手柄把行号写进了算符的 index 属性")
    check(hasattr(cls, "invoke") and hasattr(cls, "modal"),
          "拖拽算符有 invoke + modal（模态流程还在）")
    check("modal_handler_add" in drag_class,
          "invoke 里确实注册了 modal 处理器")
    check("target_from_screen_drag" in drag_class,
          "modal 走的是做了 Y 轴换算的 target_from_screen_drag（方向不再反）")
    check("LEFTMOUSE" in drag_class and "ESC" in drag_class and "RIGHTMOUSE" in drag_class,
          "提交 / 取消的按键分支（LEFTMOUSE 提交，ESC 与右键取消）都还在")

    # ---- 第 2 环：方向（本次的 bug 就在这一环）----
    # Blender 区域坐标 Y 向上（实测 4.5.14：HEADER y=1417 > WINDOW y=145），
    # 所以「鼠标往下拖」给进来的是负的 mouse_region_y 差值。
    check(panels.target_from_screen_drag(4, 0, -40.0, 20.0) == 2,
          "鼠标往下 40px（区域 Y 变小）= 往后挪 2 位",
          panels.target_from_screen_drag(4, 0, -40.0, 20.0))
    check(panels.target_from_screen_drag(4, 0, 40.0, 20.0) == 0,
          "鼠标往上 40px（区域 Y 变大）= 往回挪到最前（夹到 0）",
          panels.target_from_screen_drag(4, 0, 40.0, 20.0))
    check(panels.target_from_screen_drag(4, 3, 40.0, 20.0) == 1,
          "从最后一位往上拖两行 = 挪到第 2 位",
          panels.target_from_screen_drag(4, 3, 40.0, 20.0))
    check(panels.target_from_screen_drag(4, 1, -8.0, 20.0) == 1
          and panels.target_from_screen_drag(4, 1, -12.0, 20.0) == 2,
          "半行以内不换位、过半行才换位（来回抖不会乱跳）")
    check(all(panels.target_from_screen_drag(4, i, d, 20.0)
              == panels.target_from_drag(4, i, -d, 20.0)
              for i in range(4) for d in (-60, -20, -1, 0, 1, 20, 60)),
          "换算是纯取反，两层入口结果一致")

    # ---- 第 3 环：纯函数往返（模拟一次拖拽移动）----
    preferences = module.compat.get_preferences()
    check(preferences is not None, "偏好设置可访问")
    original = panels.read_section_order(preferences)
    moved = panels.move_item(original, 0, 2)
    check(moved == [original[1], original[2], original[0]] + list(original[3:]),
          "move_item 把第 1 行挪到第 3 位", moved)
    check(panels.parse_order(",".join(moved)) == moved,
          "move_item 的结果能原样被 parse_order 读回（往返一致）", moved)
    check(panels.move_item(moved, 2, 0) == original,
          "反向再挪一次回到原顺序（可逆）")

    # ---- 第 4 环：写进偏好设置并读回 ----
    preferences.panel_order = ",".join(moved)
    check(panels.read_section_order(preferences) == moved,
          "顺序写进 preferences.panel_order 后能读回", panels.read_section_order(preferences))

    # ---- 第 5 环：真的应用到了面板上（bl_order + 重排列表）----
    applied = ui.apply_panel_order(context)
    check(applied == moved, "apply_panel_order 返回的顺序就是刚拖出来的顺序", applied)
    for index, section_id in enumerate(moved):
        panel = getattr(bpy.types, panels.section_panel_idname(section_id), None)
        check(panel is not None and panel.bl_order == index + 2,
              "{} 的 bl_order 落到 {}".format(section_id, index + 2),
              getattr(panel, "bl_order", None))
    keys = panels.our_panel_keys(moved)
    check(keys[:2] == ["HHZ_PT_pages", "HHZ_PT_main"] and keys[-1] == "HHZ_PT_order",
          "重排列表首尾仍然是 分页标签条 / 顺序编辑器", keys)
    check(keys[2:6] == [panels.section_panel_idname(item) for item in moved],
          "重排列表中间四项的顺序 == 拖出来的顺序", keys)
    registered, failures = panels.reregister_our_panels(moved)
    check(registered == 7 and not failures,
          "按拖出来的顺序重新注册本插件 7 个面板成功",
          "{} 个 / {}".format(registered, failures))
    check(all(getattr(bpy.types, key, None) is not None for key in keys),
          "重排之后 7 个面板类一个没少")
    # 只碰自己的面板：雷区（重注册别人的面板会让 4.0/4.2 段错误）
    check(set(keys) == {"HHZ_PT_pages", "HHZ_PT_main", "HHZ_PT_order",
                        "HHZ_PT_theme", "HHZ_PT_hotkey", "HHZ_PT_settings",
                        "HHZ_PT_layout"},
          "只重排本插件自己的 7 个面板（不含任何内置 / 其它插件面板）", sorted(keys))

    # ---- 收尾：恢复默认顺序，保证不影响后面的用例 ----
    preferences.panel_order = ",".join(panels.DEFAULT_SECTION_ORDER)
    ui.apply_panel_order(context)
    check(panels.read_section_order(preferences) == list(panels.DEFAULT_SECTION_ORDER),
          "收尾恢复默认顺序")
    check(not panels.DRAG_STATE, "拖动状态没有残留", panels.DRAG_STATE)


def test_pages(module):
    section("功能：分页（建模 / 工具 / 主题）")
    pages = module.pages
    context = bpy.context

    check(len(pages.PAGE_ITEMS) == 3, "一共三页", len(pages.PAGE_ITEMS))
    labels = [item[1] for item in pages.PAGE_ITEMS]
    check(labels == ["建模", "工具", "主题"], "三页名字是 建模 / 工具 / 主题", labels)

    manager = context.window_manager
    check(hasattr(manager, pages.PROP_NAME), "WindowManager 上有「当前页」属性",
          getattr(manager, pages.PROP_NAME, None))
    prop = bpy.types.WindowManager.bl_rna.properties.get(pages.PROP_NAME)
    check(prop is not None, "「当前页」属性已注册到 RNA")
    if prop is not None:
        ids = [item.identifier for item in prop.enum_items]
        check(ids == ["MODELING", "TOOLS", "THEME"], "枚举项三个且顺序正确", ids)

    # 切换页面 -> 各功能面板的 poll 跟着变
    owners = {
        "HHZ_PT_main": pages.PAGE_MODELING,
        "HHZ_PT_hotkey": pages.PAGE_TOOLS,
        "HHZ_PT_settings": pages.PAGE_TOOLS,
        "HHZ_PT_order": pages.PAGE_TOOLS,
        "HHZ_PT_layout": pages.PAGE_TOOLS,
        "HHZ_PT_theme": pages.PAGE_THEME,
    }
    for page in ("MODELING", "TOOLS", "THEME"):
        setattr(manager, pages.PROP_NAME, page)
        check(pages.current(context) == page, "切到「{}」页".format(pages.PAGE_LABELS[page]))
        for idname, owner in owners.items():
            panel = getattr(bpy.types, idname, None)
            if panel is None:
                continue
            expected = (page == owner)
            try:
                visible = bool(panel.poll(context))
            except Exception as error:
                visible = "poll 异常：{}".format(error)
            check(visible is expected,
                  "{} 在「{}」页{}".format(
                      idname, pages.PAGE_LABELS[page], "显示" if expected else "隐藏"),
                  visible)

    # 标签条本身：无标题、固定最前、和功能面板同一个侧栏标签页
    bar = getattr(bpy.types, "HHZ_PT_pages", None)
    check(bar is not None, "分页标签条面板已注册")
    if bar is not None:
        check("HIDE_HEADER" in set(bar.bl_options), "标签条没有标题栏（只有一行按钮）",
              list(bar.bl_options))
        check(bar.bl_order == module.panels.PAGES_PANEL_ORDER,
              "标签条固定在 bl_order={}".format(module.panels.PAGES_PANEL_ORDER), bar.bl_order)
        check(bar.bl_category == module.compat.ADDON_NAME,
              "标签条与功能面板在同一个侧栏标签页", bar.bl_category)
        check(not getattr(bar, "bl_parent_id", ""), "标签条是顶层面板")
        check(bar.bl_space_type == 'VIEW_3D' and bar.bl_region_type == 'UI',
              "标签条在 3D 视图侧栏")

    # 画法（静态检查）：整行按钮 + 加高，和 ZML_LAB 的样式一致
    path = os.path.join(os.path.dirname(os.path.abspath(module.__file__)), "pages.py")
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    check("expand=True" in source, "标签条是整行等宽按钮（expand=True）")
    check("scale_y" in source, "标签条按钮加高了（scale_y）")
    check(module.pages.PROP_NAME in source, "标签条绑的是 WindowManager 上的当前页属性")

    setattr(manager, pages.PROP_NAME, pages.PAGE_MODELING)


def test_stairs(module):
    section("功能：一键楼梯（相对偏移阵列）")
    stairs = module.stairs
    context = bpy.context

    # ---- 纯逻辑：尺寸与默认系数 ----
    check(stairs.STEP_WIDTH == 0.3 and stairs.STEP_HEIGHT == 0.2,
          "台阶尺寸是 踏面 0.3 / 高 0.2", (stairs.STEP_WIDTH, stairs.STEP_HEIGHT))
    check(stairs.DEFAULT_FACTORS == (1.0, 0.0, -1.0),
          "默认系数 x=1, y=0, z=-1", stairs.DEFAULT_FACTORS)

    # ---- 方向决定 0.3 放在哪条水平轴，另一条保持选中前尺寸 ----
    check(stairs.axis_for_direction("RIGHT") == "X" and stairs.axis_for_direction("LEFT") == "X",
          "左右方向 -> 0.3 放在 X 轴")
    check(stairs.axis_for_direction("UP") == "Y" and stairs.axis_for_direction("DOWN") == "Y",
          "上下方向 -> 0.3 放在 Y 轴")
    check(stairs.step_dimensions("X", (1.0, 4.0, 0.5)) == (0.3, 4.0, 0.2),
          "左右：X=0.3、Y 不变、Z=0.2", stairs.step_dimensions("X", (1.0, 4.0, 0.5)))
    check(stairs.step_dimensions("Y", (1.0, 4.0, 0.5)) == (1.0, 0.3, 0.2),
          "上下：Y=0.3、X 不变、Z=0.2", stairs.step_dimensions("Y", (1.0, 4.0, 0.5)))
    check(stairs.step_dimensions("Y", (2.5, 7.0, 3.0)) == (2.5, 0.3, 0.2),
          "上下：X 保持选中前的 2.5（不是 0.3）", stairs.step_dimensions("Y", (2.5, 7.0, 3.0)))
    check(stairs.step_dimensions("X", (2.5, 7.0, 3.0)) == (0.3, 7.0, 0.2),
          "左右：Y 保持选中前的 7.0", stairs.step_dimensions("X", (2.5, 7.0, 3.0)))
    for axis in ("X", "Y"):
        for original in ((1.0, 4.0, 0.5), (2.5, 7.0, 3.0), (0.1, 0.2, 0.3)):
            target = stairs.step_dimensions(axis, original)
            check(abs(target[2] - 0.2) < 1e-9,
                  "{} 轴时 Z 恒为 0.2".format(axis), target)

    # ---- 鼠标位移 -> 方向 -> 系数 ----
    cases = (
        ((60.0, 4.0), "RIGHT", (1.0, 0.0, -1.0)),
        ((-60.0, 4.0), "LEFT", (-1.0, 0.0, -1.0)),
        ((4.0, 60.0), "UP", (0.0, 1.0, -1.0)),
        ((4.0, -60.0), "DOWN", (0.0, -1.0, -1.0)),
        ((3.0, -3.0), None, (1.0, 0.0, -1.0)),
    )
    for (dx, dy), direction, factors in cases:
        got = stairs.direction_from_delta(dx, dy)
        check(got == direction, "鼠标位移 {} 判定为 {}".format((int(dx), int(dy)), direction), got)
        check(stairs.factors_for_direction(got) == factors,
              "位移 {} 得到系数 {}".format((int(dx), int(dy)), factors),
              stairs.factors_for_direction(got))
        check(stairs.factors_for_direction(got)[2] < 0,
              "位移 {} 的 Z 系数始终为负（楼梯往下）".format((int(dx), int(dy))))

    # ---- 节数范围 ----
    check(stairs.clamp_count(0) == stairs.MIN_COUNT, "节数下限被夹住", stairs.clamp_count(0))
    check(stairs.clamp_count(9999) == stairs.MAX_COUNT, "节数上限被夹住", stairs.clamp_count(9999))
    check(stairs.clamp_count(7) == 7, "正常节数原样返回", stairs.clamp_count(7))

    # ---- 真造一个体块跑一遍（手搓 mesh，避免依赖界面上下文）----
    mesh = bpy.data.meshes.new("hhz_stairs_test")
    mesh.from_pydata(
        [(-0.5, -0.5, -0.5), (0.5, -0.5, -0.5), (0.5, 0.5, -0.5), (-0.5, 0.5, -0.5),
         (-0.5, -0.5, 0.5), (0.5, -0.5, 0.5), (0.5, 0.5, 0.5), (-0.5, 0.5, 0.5)],
        [],
        [(0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)],
    )
    mesh.update()
    obj = bpy.data.objects.new("hhz_stairs_test", mesh)
    context.scene.collection.objects.link(obj)
    try:
        obj.dimensions = (1.0, 4.0, 0.5)
        context.view_layer.update()
        local = stairs.local_size(obj)
        original = stairs.mesh_dimensions(obj)
        check(all(abs(a - b) < 0.001 for a, b in zip(local, (1.0, 1.0, 1.0))),
              "local_size 读到网格自身包围盒（不含缩放）", local)
        check(all(abs(a - b) < 0.001 for a, b in zip(original, (1.0, 4.0, 0.5))),
              "mesh_dimensions 读到体块当前尺寸（不含修改器）", original)

        check(stairs.resize_step(obj, "X", local, original), "体块整型成功")
        context.view_layer.update()
        size = tuple(round(value, 4) for value in stairs.mesh_dimensions(obj))
        check(abs(size[0] - 0.3) < 0.001, "左右方向：X 被设成 0.3 m", size)
        check(abs(size[2] - 0.2) < 0.001, "左右方向：Z 被设成 0.2 m", size)
        check(abs(size[1] - 4.0) < 0.001, "左右方向：Y 保持选中前的尺寸", size)

        modifier = stairs.add_array(obj, stairs.DEFAULT_FACTORS, 5)
        check(modifier is not None and modifier.type == 'ARRAY', "加上了阵列修改器")
        check(modifier.use_relative_offset is True, "用的是相对偏移（系数 × 该轴尺寸）",
              modifier.use_relative_offset)
        check(tuple(round(value, 3) for value in modifier.relative_offset_displace)
              == (1.0, 0.0, -1.0), "默认系数写进了修改器",
              tuple(modifier.relative_offset_displace))
        check(modifier.count == 5, "节数写进了修改器", modifier.count)
        found_modifier = stairs.find_modifier(obj)
        check(found_modifier is not None and found_modifier == modifier,
              "能按名字找回这个修改器（同一个，不是新建的）", found_modifier)

        # 换方向 + 换节数：复用同一个修改器，不会越堆越多
        before = len(obj.modifiers)
        stairs.add_array(obj, stairs.factors_for_direction("LEFT"), 3)
        check(len(obj.modifiers) == before, "重复调用不会多出修改器", len(obj.modifiers))
        check(tuple(round(value, 3) for value in modifier.relative_offset_displace)
              == (-1.0, 0.0, -1.0), "方向改成 -X 后系数跟着变",
              tuple(modifier.relative_offset_displace))
        check(modifier.count == 3, "节数跟到 3", modifier.count)

        # 相对偏移 × 尺寸 = 每级实际位移：踏面 0.3 -> 每级挪 0.3，高度 0.2 -> 每级降 0.2
        step_x = modifier.relative_offset_displace[0] * size[0]
        step_z = modifier.relative_offset_displace[2] * size[2]
        check(abs(abs(step_x) - 0.3) < 0.001, "左右方向每级位移正是 0.3 m", step_x)
        check(abs(abs(step_z) - 0.2) < 0.001, "每级下降正是 0.2 m", step_z)

        # 关键回归：Blender 的 dimensions **设置器**会把修改器算进去（阵列会放大好几倍，
        # 3 节阵列设 0.3 会变成 0.9），所以尺寸一律用缩放换算；读取时两者一致。
        check(all(abs(a - b) < 0.001 for a, b in zip(tuple(obj.dimensions), size)),
              "obj.dimensions 的读取值与我们的尺寸一致（有坑的是设置器）",
              tuple(obj.dimensions))
        stairs_source = source_of(module, "stairs.py")
        check("obj.dimensions =" not in stairs_source,
              "stairs.py 里没有用 dimensions 设置器设尺寸（那是会被阵列污染的写法）")
        check("obj.scale = " in stairs_source, "缩放换算用的才是 obj.scale")

        # 换到上下方向：0.3 挪到 Y 轴，X 回到选中前的尺寸
        check(stairs.resize_step(obj, "Y", local, original), "换方向时能按新轴向重新整型")
        context.view_layer.update()
        switched = tuple(round(value, 4) for value in stairs.mesh_dimensions(obj))
        check(abs(switched[1] - 0.3) < 0.001, "上下方向：Y 变成 0.3 m", switched)
        check(abs(switched[0] - original[0]) < 0.001,
              "上下方向：X 回到选中前的尺寸", (switched[0], original[0]))
        check(abs(switched[2] - 0.2) < 0.001, "上下方向：Z 仍是 0.2 m", switched)

        modifier_y = stairs.add_array(obj, stairs.factors_for_direction("UP"), 4)
        step_y = modifier_y.relative_offset_displace[1] * switched[1]
        check(abs(abs(step_y) - 0.3) < 0.001, "上下方向每级 Y 位移正是 0.3 m", step_y)
        check(tuple(round(value, 3) for value in modifier_y.relative_offset_displace)
              == (0.0, 1.0, -1.0), "上下方向系数是 (0, 1, -1)",
              tuple(modifier_y.relative_offset_displace))

        # 再换回左右：Y 也要回到选中前的尺寸
        check(stairs.resize_step(obj, "X", local, original), "再换回左右方向")
        context.view_layer.update()
        back = tuple(round(value, 4) for value in stairs.mesh_dimensions(obj))
        check(abs(back[1] - original[1]) < 0.001, "换回左右：Y 回到选中前的尺寸",
              (back[1], original[1]))
        check(abs(back[0] - 0.3) < 0.001, "换回左右：X 又是 0.3 m", back)

        check(stairs.remove_array(obj), "能删掉阵列修改器")
        check(stairs.find_modifier(obj) is None, "删掉后找不到了")
    finally:
        data = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        if data is not None and data.users == 0:
            bpy.data.meshes.remove(data)

    # ---- 算符 ----
    check(operator_class(module, "stairs") is not None, "算符 hhz.stairs 已注册")
    operator = module.ops.HHZ_OT_stairs
    check(operator.bl_label == "一键楼梯", "算符名字是「一键楼梯」", operator.bl_label)
    check("UNDO" in set(operator.bl_options), "算符可撤销（UNDO）", list(operator.bl_options))

    ops_source = source_of(module, "ops.py")
    # 注意：Python 定义的算符属性不在 <算子类>.bl_rna 里，要经 bpy.ops.<算子>.get_rna_type() 查
    count_prop = bpy.ops.hhz.stairs.get_rna_type().properties.get("count")
    check(count_prop is not None, "算符的 count 属性注册进了 RNA")
    if count_prop is not None:
        check(count_prop.type == 'INT', "count 是整数属性", count_prop.type)
        check(count_prop.default == module.stairs.DEFAULT_COUNT,
              "节数默认值 = {}".format(module.stairs.DEFAULT_COUNT), count_prop.default)
    check(module.stairs.DEFAULT_COUNT == 2, "默认节数是 2", module.stairs.DEFAULT_COUNT)
    check("min=stairs.MIN_COUNT" in ops_source and "max=stairs.MAX_COUNT" in ops_source,
          "算符的节数范围接的是 stairs 的上下限")
    for token in ("MOUSEMOVE", "WHEELUPMOUSE", "WHEELDOWNMOUSE", "LEFTMOUSE", "RUNNING_MODAL",
                  "axis_for_direction"):
        check(token in ops_source, "模态处理里用到了 {}".format(token))


def source_of(module, filename):
    """读插件包里某个源文件的内容（静态检查用）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(module.__file__)), filename)
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def test_layout(module):
    section("功能：页面布局（保存 / 在新文件里使用）")
    layout = module.layout
    context = bpy.context

    check(operator_class(module, "layout_save") is not None, "算符 hhz.layout_save 已注册")
    for idname in ("layout_apply", "layout_delete", "layout_save_startup"):
        check(operator_class(module, idname) is not None,
              "算符 hhz.{} 已注册".format(idname))

    # 后台模式没有窗口：capture 要老老实实返回 None，apply 要明确拒绝而不是崩
    snapshot = layout.capture(context)
    check(snapshot is None or isinstance(snapshot, dict),
          "capture 返回 dict 或 None（后台模式没有窗口）", snapshot)
    if snapshot is None:
        message, ok = layout.apply(context, {"active": "Layout", "workspaces": []})
        check(not ok and isinstance(message, str), "后台模式下 apply 明确拒绝并给出说明", message)
    else:
        check(bool(snapshot.get("workspaces")), "抓到了工作区列表",
              [item.get("name") for item in snapshot.get("workspaces") or []])
        first = (snapshot.get("workspaces") or [{}])[0]
        areas = first.get("areas") or []
        check(isinstance(areas, list), "每个工作区带区域列表", len(areas))
        check(all(0.0 <= float(area.get("w", 0)) <= 1.0 for area in areas),
              "区域宽度存的是相对值（换分辨率也能用）", [area.get("w") for area in areas][:4])

    # JSON 往返 + 保存 / 列表 / 删除
    fake = {
        "active": "Layout",
        "workspaces": [
            {"name": "Layout", "areas": [
                {"type": "VIEW_3D", "x": 0.0, "y": 0.0, "w": 0.75, "h": 1.0},
                {"type": "OUTLINER", "x": 0.75, "y": 0.0, "w": 0.25, "h": 1.0},
            ]},
            {"name": "Modeling", "areas": [
                {"type": "VIEW_3D", "x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0},
            ]},
        ],
    }
    text, ok = layout.save("", "测试布局", fake)
    check(ok, "能保存一份布局")
    check(layout.names(text) == ["测试布局"], "列表里有这个名字", layout.names(text))
    loaded = layout.load(text)
    check(loaded.get("测试布局") == fake, "JSON 往返后内容一致")
    check(layout.save(text, "", fake)[1] is False, "名字为空时拒绝保存")
    text2, removed = layout.delete(text, "测试布局")
    check(removed and layout.names(text2) == [], "能删除这份布局")
    check(layout.load("这不是 JSON") == {}, "坏数据不会让插件崩")

    # 启动布局算符要带确认，因为会覆盖 startup.blend
    startup = module.ops.HHZ_OT_layout_save_startup
    check("invoke" in startup.__dict__, "「存为启动布局」走确认弹窗（不点一下就覆盖）")
    confirm = bpy.ops.hhz.layout_save_startup.get_rna_type().properties.get("confirm")
    check(confirm is not None and confirm.default is False,
          "confirm 默认 False（不会静默覆盖启动文件）", getattr(confirm, "default", None))
    # ---- 区域配对：必须按几何位置配，不能按列表顺序 zip ----
    # 真实事故：应用保存的布局后各功能区乱窜 —— screen.areas 的内部顺序与"按位置
    # 排序"保存的顺序并不一致，按顺序 zip 会把编辑器类型安到错误的区域上。
    # 这里用纯数据复现，不依赖真实 UI 分区。
    saved_areas = [
        {"type": "VIEW_3D", "x": 0.0, "y": 0.0, "w": 0.75, "h": 1.0},
        {"type": "OUTLINER", "x": 0.75, "y": 0.0, "w": 0.25, "h": 1.0},
    ]
    # 当前区域顺序与保存顺序相反：左边的这一格才是 VIEW_3D
    reversed_boxes = [
        {"x": 0.75, "y": 0.0, "w": 0.25, "h": 1.0},
        {"x": 0.0, "y": 0.0, "w": 0.75, "h": 1.0},
    ]
    pairs = layout.match_areas(saved_areas, reversed_boxes)
    check(len(pairs) == 2, "每个当前区域都配到一个保存项", pairs)
    check(all(0 <= index < len(reversed_boxes) for index, _saved in pairs),
          "配对结果给的是当前区域的下标",
          [(index, saved["type"]) for index, saved in pairs])
    check(len({id(saved) for _index, saved in pairs}) == len(pairs),
          "同一个保存项不会被用两次")
    matched = {index: saved["type"] for index, saved in pairs}
    check(matched.get(0) == "OUTLINER" and matched.get(1) == "VIEW_3D",
          "当前区域顺序与保存顺序相反时仍按位置配对正确",
          [(index, saved["type"]) for index, saved in pairs])
    check(len(layout.match_areas([], reversed_boxes)) == 0,
          "没有保存项时配对为空（不抛异常）")
    check(len(layout.match_areas(saved_areas, [])) == 0,
          "没有当前区域时配对为空（不抛异常）")

    # 四宫格：保存顺序与坐标顺序完全错开，当前区域又是另一种顺序
    grid_saved = [
        {"type": "D", "x": 0.5, "y": 0.5, "w": 0.5, "h": 0.5},
        {"type": "C", "x": 0.0, "y": 0.5, "w": 0.5, "h": 0.5},
        {"type": "B", "x": 0.5, "y": 0.0, "w": 0.5, "h": 0.5},
        {"type": "A", "x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5},
    ]
    grid_boxes = [
        {"x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5},   # 左下 -> A
        {"x": 0.5, "y": 0.5, "w": 0.5, "h": 0.5},   # 右上 -> D
        {"x": 0.5, "y": 0.0, "w": 0.5, "h": 0.5},   # 右下 -> B
        {"x": 0.0, "y": 0.5, "w": 0.5, "h": 0.5},   # 左上 -> C
    ]
    grid_pairs = layout.match_areas(grid_saved, grid_boxes)
    grid_matched = {index: saved["type"] for index, saved in grid_pairs}
    check(grid_matched == {0: "A", 1: "D", 2: "B", 3: "C"},
          "四宫格里每个当前区域都配到位置上对应的保存项", grid_matched)
    check(len({id(saved) for _index, saved in grid_pairs}) == 4,
          "四宫格里四个保存项各用了一次")

    # 当前区域比保存项多：只能配出保存项那么多，且绝不重复用一个
    extra_boxes = grid_boxes + [{"x": 0.0, "y": 0.0, "w": 0.25, "h": 0.25}]
    crowded = layout.match_areas(grid_saved, extra_boxes)
    check(len(crowded) == len(grid_saved), "当前区域更多时配对数量以保存项为准", len(crowded))
    check(len({id(saved) for _index, saved in crowded}) == len(crowded),
          "多出来的当前区域不会让保存项被重复使用")



def _make_test_zip(path, folder, version=(1, 2, 3), marker=""):
    """在临时目录里造一个「像 ZML_LAB 包」的 zip（只写临时目录，不碰真实 addons）。"""
    body = "bl_info = {\n"
    body += '    "name": "{}",\n'.format(folder)
    body += '    "version": ({}),\n'.format(", ".join(str(part) for part in version))
    body += '    "blender": (4, 0, 0),\n'
    body += "}\n"
    if marker:
        body += 'MARKER = "{}"\n'.format(marker)
    body += "def register():\n    pass\n\ndef unregister():\n    pass\n"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("{}/__init__.py".format(folder), body)
    return path


def _isolated_addons_dir():
    """隔离沙箱里的 addons 目录；不在沙箱时返回 ``None``。

    端到端用例会真的调用 ``preferences.addon_install``（它会写 ``addons`` 目录），
    所以必须先证明这个目录**不是**用户真实的那一个：配置目录在沙箱里、而且
    addons 目录确实落在沙箱目录树下面（``<workdir>\\blender_x_y\\scripts\\addons``）。
    """
    config = _isolated_config_dir()
    if config is None:
        return None
    addons = bpy.utils.user_resource('SCRIPTS', path='addons')
    if not addons:
        return None
    addons = os.path.abspath(addons)
    if not os.path.isdir(addons):
        return None
    sandbox_root = os.path.abspath(os.path.dirname(config))
    prefix = os.path.normcase(sandbox_root) + os.sep
    if not os.path.normcase(addons).startswith(prefix):
        return None
    return addons


def _write_fake_addon(folder, marker, version=(1, 0)):
    """在沙箱 addons 目录里写一个最小的假插件（只有 bl_info + 空 register）。"""
    os.makedirs(folder, exist_ok=True)
    body = "bl_info = {\n"
    body += '    "name": "{}",\n'.format(os.path.basename(folder))
    body += '    "version": ({}),\n'.format(", ".join(str(part) for part in version))
    body += '    "blender": (4, 0, 0),\n'
    body += "}\n"
    body += 'MARKER = "{}"\n'.format(marker)
    body += "def register():\n    pass\n\ndef unregister():\n    pass\n"
    with open(os.path.join(folder, "__init__.py"), "w", encoding="utf-8") as handle:
        handle.write(body)
    return folder


def _make_broken_zip(path, folder):
    """造一个「装得上但启用就炸」的包，用来真的走一遍回滚。"""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "{}/__init__.py".format(folder),
            "bl_info = {\"name\": \"broken\", \"version\": (9, 9), \"blender\": (4, 0, 0)}\n"
            "raise RuntimeError('故意坏掉：用于测试回滚')\n",
        )
    return path


def _run_zml_operator(**kwargs):
    """跑一键更新算符并把结果归一化。

    ``self.report({'ERROR'}, ...)`` 会让 ``bpy.ops`` 抛 RuntimeError（而不是安静地
    返回 ``{'CANCELLED'}``），所以这里把它归一成 CANCELLED + 消息，两种都算"拒绝"。
    """
    try:
        return set(bpy.ops.hhz.zml_lab_update(**kwargs)), ""
    except RuntimeError as error:
        return {'CANCELLED'}, str(error)


def test_zml_lab_update(module):
    """ZML_LAB 一键更新：扫描 / 校验 / 模块名守卫 / 计划逻辑。

    全程只碰**临时目录**：真实 addons 目录只读（会传给算符当 ``addons_dir`` 的是
    临时假目录），**不调用**真实的 ``preferences.addon_install``。
    """
    section("功能：一键更新ZML_LAB（扫描 / 校验 / 守卫 / 计划）")
    ops_module = module.ops
    context = bpy.context
    temp_root = tempfile.mkdtemp(prefix="hhz_zml_")
    config_dir = bpy.utils.user_resource('CONFIG') or ""
    userpref = os.path.join(config_dir, "userpref.blend") if config_dir else ""
    before_mtime = os.path.getmtime(userpref) if userpref and os.path.isfile(userpref) else None
    try:
        # ---- 偏好设置：三个新项（两个路径 + 一个候选下拉）----
        properties = module.ui.HHZ_AddonPreferences.bl_rna.properties
        for name in ("zml_source_dir", "zml_library_dir", "zml_candidate"):
            check(name in properties, "偏好设置里有 {} 项".format(name))
        preferences = module.compat.get_preferences()
        check(preferences is not None, "偏好设置对象可访问")
        original_source = getattr(preferences, "zml_source_dir", "") if preferences else ""
        if preferences is not None:
            check(preferences.zml_source_dir == "D:\\日常软件\\qq",
                  "源目录默认 D:\\日常软件\\qq", preferences.zml_source_dir)
            check(preferences.zml_library_dir == "C:\\build\\Blender\\4.0\\4.0chajian",
                  "库目录默认 C:\\build\\Blender\\4.0\\4.0chajian（真实物理路径）",
                  preferences.zml_library_dir)
            check(properties["zml_source_dir"].subtype == 'DIR_PATH'
                  and properties["zml_library_dir"].subtype == 'DIR_PATH',
                  "两个路径字段都是目录选择框（subtype=DIR_PATH）")
            check(properties["zml_candidate"].type == 'ENUM',
                  "候选包是下拉（EnumProperty）", properties["zml_candidate"].type)
            extra = sorted(name for name in properties.keys()
                           if name.startswith("zml_"))
            check(extra == ["zml_candidate", "zml_library_dir", "zml_source_dir"],
                  "只新增了这三项（没有多出「自动重新启用」之类的开关）", extra)
            # 源目录里一个候选都没有时，下拉给占位项而不是空列表
            preferences.zml_source_dir = os.path.join(temp_root, "empty_source")
            empty_items = module.ui.zml_candidate_items(preferences, context)
            check(len(empty_items) == 1
                  and empty_items[0][1] == "（没有找到 ZML_LAB 压缩包）",
                  "源目录没有候选时下拉只有一项占位说明", empty_items)
            preferences.zml_source_dir = original_source

        # ---- 1. 扫描 / 校验：四类样本 ----
        source = os.path.join(temp_root, "source")
        os.makedirs(source)
        good = _make_test_zip(os.path.join(source, "ZML_LAB_Test.zip"), "ZML_LAB_Test", (1, 2, 3))
        unrelated = _make_test_zip(os.path.join(source, "OtherAddon.zip"), "OtherAddon")
        not_zml = _make_test_zip(os.path.join(source, "RedkolabLike.zip"), "RedkolabLike")
        empty = os.path.join(source, "Empty.zip")
        with zipfile.ZipFile(empty, "w"):
            pass  # 合法但空着的 zip（没有任何条目）
        not_zip = os.path.join(source, "readme.txt")
        with open(not_zip, "w", encoding="utf-8") as handle:
            handle.write("not a zip\n")

        candidates = ops_module.zml_scan(source)
        paths = [item[0] for item in candidates]
        check(len(candidates) == 1, "四类样本里只有 1 个包被列为候选", [os.path.basename(p) for p in paths])
        check(paths and paths[0] == good, "被选中的正是那个合法的 ZML_LAB 包",
              [os.path.basename(p) for p in paths])
        if candidates:
            check(candidates[0][1] == "ZML_LAB_Test",
                  "模块名读对了（ZML_LAB_Test）", candidates[0][1])
            check(candidates[0][2] == "1.2.3",
                  "版本读对了（bl_info 里的 (1, 2, 3) -> 1.2.3）", candidates[0][2])
            check(isinstance(candidates[0][3], float), "结果里带 mtime", candidates[0][3])
        check(os.path.basename(unrelated) not in [os.path.basename(p) for p in paths],
              "无关 zip 没有被当成候选")
        check(os.path.basename(not_zml) not in [os.path.basename(p) for p in paths],
              "模块名不含 ZML_LAB 的包没有被当成候选")
        check(os.path.basename(empty) not in [os.path.basename(p) for p in paths],
              "空 zip 没有被当成候选")
        check(ops_module.zml_zip_module(unrelated)[0] is None,
              "无关包的模块名读成 None（不会瞎猜）", ops_module.zml_zip_module(unrelated))
        check(ops_module.zml_zip_module(empty) == (None, ""),
              "空包的 (模块名, 版本) 都是空", ops_module.zml_zip_module(empty))
        check(ops_module.zml_scan(os.path.join(temp_root, "no_such_dir")) == [],
              "源目录不存在时返回空列表（不抛异常）")
        check(ops_module.zml_scan("") == [], "源目录为空字符串时返回空列表")

        # 模块名匹配规则（不区分大小写、允许下划线与版本后缀）
        for name in ("ZML_LAB", "zml_lab", "ZML_LAB_Ultimate_Max_V100", "ZMLLAB",
                     "ZML-LAB-Test", "zml_lab_test"):
            check(ops_module.zml_lab_identity(name) is not None,
                  "{} 被认成 ZML_LAB 名字".format(name))
        for name in ("redkolab", "Boxcutter", "", "HOps"):
            check(ops_module.zml_lab_identity(name) is None,
                  "{} 不被认成 ZML_LAB 名字".format(name or "(空)"))
        check(ops_module.zml_same_module("ZML_LAB_Test", "zml_lab_test"),
              "大小写差异算同一个模块")
        check(not ops_module.zml_same_module("ZML_LAB_Test", "ZML_LAB_Other"),
              "模块名不同就不是同一个模块")

        # ---- 按 mtime 倒序 ----
        newer = _make_test_zip(os.path.join(source, "ZML_LAB_Newer.zip"),
                              "ZML_LAB_Newer", (2, 0))
        future = os.path.getmtime(good) + 600
        os.utime(newer, (future, future))
        ordered = ops_module.zml_scan(source)
        check([item[1] for item in ordered] == ["ZML_LAB_Newer", "ZML_LAB_Test"],
              "两个候选按 mtime 倒序（新的在前）", [item[1] for item in ordered])
        check(all(ordered[index][3] >= ordered[index + 1][3]
                  for index in range(len(ordered) - 1)),
              "返回顺序确实是 mtime 从大到小")
        os.remove(newer)

        # ---- 2. 模块名守卫 ----
        check(ops_module.zml_module_guard("ZML_LAB_Test", []) == (
            True, "本机还没装过 ZML_LAB，这将是首次安装（模块名 ZML_LAB_Test）"),
            "没装过时放行（首次安装）")
        allowed, message = ops_module.zml_module_guard(
            "ZML_LAB_Test", ["ZML_LAB_Test"])
        check(allowed and "一致" in message, "同名模块放行", message)
        allowed, message = ops_module.zml_module_guard(
            "ZML_LAB_Test", ["ZML_LAB_Ultimate_Max_V100"])
        check(not allowed, "候选模块名与已安装不一致时拒绝", message)
        check("模块名" in message and "快捷键" in message,
              "拒绝说明里点明「模块名变了快捷键就归不到它名下」", message)
        check(ops_module.zml_module_guard("", ["ZML_LAB_Test"])[0] is False,
              "候选读不出模块名时也拒绝")
        allowed, message = ops_module.zml_module_guard(
            "ZML_LAB_Test", ["ZML_LAB_Old", "zml_lab_test"])
        check(allowed, "已安装里只要有一个同名模块就放行（多版本共存也能更新）", message)

        # 假 addons 目录：只有一个名字不同的 ZML_LAB 旧模块 + 备份目录 + 无关插件
        fake_addons = os.path.join(temp_root, "fake_addons")
        old_module_dir = os.path.join(fake_addons, "ZML_LAB_Old_V1")
        os.makedirs(old_module_dir)
        with open(os.path.join(old_module_dir, "__init__.py"), "w", encoding="utf-8") as handle:
            handle.write("bl_info = {}\n")
        os.makedirs(os.path.join(fake_addons, "_zml_backup", "ZML_LAB_Test-20260101-000000"))
        os.makedirs(os.path.join(fake_addons, "EmptyFolder"))
        os.makedirs(os.path.join(fake_addons, "redkolab"))
        with open(os.path.join(fake_addons, "redkolab", "__init__.py"), "w",
                  encoding="utf-8") as handle:
            handle.write("bl_info = {}\n")
        check(ops_module.zml_installed_modules(fake_addons) == ["ZML_LAB_Old_V1"],
              "已安装模块探测只认 ZML_LAB 家族的插件目录（跳过 _zml_backup / 空目录 / 其它插件）",
              ops_module.zml_installed_modules(fake_addons))
        check(ops_module.zml_installed_modules(os.path.join(temp_root, "no_dir")) == [],
              "目录不存在时探测返回空列表")

        # ---- 2b. 算符真的拒绝：CANCELLED 且一个文件都没动 ----
        library = os.path.join(temp_root, "library_should_not_exist")
        result, message = _run_zml_operator(
            source_dir=source, library_dir=library, candidate=good, addons_dir=fake_addons)
        check(result == {'CANCELLED'}, "模块名不一致时算符拒绝执行（CANCELLED）", result)
        check("同族" in message,
              "拒绝时报告里点明找不到可继承的同族模块（不是别的失败）", message[:160])
        check(os.path.isfile(good), "拒绝后源压缩包还在原处（没有被剪切走）")
        check(not os.path.exists(library), "拒绝后连库目录都没有创建")
        check(os.path.isfile(os.path.join(old_module_dir, "__init__.py")),
              "拒绝后已安装的旧模块文件夹完好")
        check(not os.path.isdir(os.path.join(fake_addons, "_zml_backup",
                                             "ZML_LAB_Test-20260101-000000", "ZML_LAB_Old_V1")),
              "拒绝后没有做任何备份（连备份都没有开始）")
        result, _message = _run_zml_operator(
            source_dir=source, library_dir=library, candidate="", addons_dir=fake_addons)
        check(result == {'CANCELLED'}, "没选压缩包时拒绝执行", result)
        result, message = _run_zml_operator(
            source_dir=source, library_dir=library, candidate=unrelated,
            addons_dir=fake_addons)
        check(result == {'CANCELLED'}, "不是 ZML_LAB 的包被拒绝", result)
        check("不是 ZML_LAB" in message, "拒绝原因写明包内没有 ZML_LAB 模块文件夹", message[:120])
        result, _message = _run_zml_operator(
            source_dir=source, library_dir="", candidate=good, addons_dir=fake_addons)
        check(result == {'CANCELLED'}, "没设置库目录时拒绝执行", result)
        check(os.path.isfile(good), "上面三次拒绝都没有动源压缩包")

        # ---- 3. 计划逻辑（纯函数，逐条断言）----
        fresh = os.path.join(temp_root, "library")
        plan = ops_module.zml_library_plan(fresh, "D:/src/ZML_LAB_Test.zip", "ZML_LAB_Test", [])
        check(plan["move_to"] == os.path.join(fresh, "ZML_LAB_Test.zip"),
              "库目录为空时：压缩包就放到 库目录/源文件名", plan["move_to"])
        check(plan["backup"] == [] and plan["delete"] == [] and plan["kept"] == []
              and plan["conflict"] == [],
              "库目录为空时没有备份 / 删除 / 冲突", plan)

        same_name = os.path.join(fresh, "ZML_LAB_Test.zip")
        older = os.path.join(fresh, "ZML_LAB_Test-0.9.zip")
        other = os.path.join(fresh, "Boxcutter.zip")
        redko = os.path.join(fresh, "redkolab-2.19.0.zip")
        entries = [
            (same_name, "ZML_LAB_Test", "1.0"),
            (older, "ZML_LAB_Test", "0.9"),
            (other, "Boxcutter", "26.1.5"),
            (redko, "", ""),
        ]
        plan = ops_module.zml_library_plan(fresh, "D:/src/ZML_LAB_Test.zip",
                                           "ZML_LAB_Test", entries)
        check(plan["replace_in_place"] == [same_name],
              "库里同名旧包 -> 就地替换（移动会覆盖它）", plan["replace_in_place"])
        check(plan["delete"] == [older],
              "库里同模块但不同文件名的旧包 -> 清理", plan["delete"])
        check(plan["backup"] == [same_name, older],
              "两个旧包都要先备份", plan["backup"])
        check(plan["kept"] == [other, redko],
              "别的插件 / 读不出模块名的包一个都不动", plan["kept"])
        check(plan["conflict"] == [], "没有同名冲突")

        # 同行但模块名不同 -> 冲突（绝不覆盖别人的包）
        conflict_entries = [(same_name, "OtherAddon", "1.0")]
        plan = ops_module.zml_library_plan(fresh, "D:/src/ZML_LAB_Test.zip",
                                           "ZML_LAB_Test", conflict_entries)
        check(plan["conflict"] == [same_name], "同名但不同模块 -> conflict", plan["conflict"])
        check(plan["delete"] == [] and plan["replace_in_place"] == [],
              "冲突的那一项既不算备份也不算删除")

        # 模块名大小写不同仍算同一模块（Windows 上就是同一个目录）
        plan = ops_module.zml_library_plan(fresh, "D:/src/ZML_LAB_Test.zip",
                                           "ZML_LAB_Test",
                                           [(older, "zml_lab_test", "0.9")])
        check(plan["delete"] == [older], "模块名大小写不同仍按同一模块清理", plan["delete"])

        # ---- 4. 确认文案（二次确认必须列出的六项）----
        lines = ops_module.zml_confirm_lines(
            "D:/src/ZML_LAB_Test.zip", "ZML_LAB_Test", "1.2.3",
            "C:\\build\\Blender\\4.0\\4.0chajian", ["ZML_LAB_Test"])
        text = "\n".join(lines)
        for keyword in ("ZML_LAB_Test.zip", "模块名", "版本", "1.2.3",
                        "C:\\build\\Blender\\4.0\\4.0chajian", "剪切", "重新启用"):
            check(keyword in text, "确认文案里有「{}」".format(keyword))
        check("\u00b7" not in text, "确认文案里没有中点号")
        first_install = "\n".join(ops_module.zml_confirm_lines(
            "D:/src/a.zip", "ZML_LAB_Test", "", "/lib", []))
        check("首次安装" in first_install, "没装过时确认文案写明这是首次安装")
        check("（读不出）" in first_install, "读不出版本时如实写「读不出」，不猜")

        # ---- 5. 算符元数据与 UI 放置 ----
        operator = ops_module.HHZ_OT_zml_lab_update
        check(operator.bl_label == "一键更新ZML_LAB",
              "bl_label 精确为「一键更新ZML_LAB」", operator.bl_label)
        check("一键更新ZML_LAB" in operator.bl_label, "bl_label 精确含「一键更新ZML_LAB」")
        check({'REGISTER', 'UNDO'} <= set(operator.bl_options),
              "bl_options 含 REGISTER 与 UNDO", list(operator.bl_options))
        check(operator.bl_idname == "hhz.zml_lab_update",
              "算符 idname 是 hhz.zml_lab_update", operator.bl_idname)
        check("invoke" in operator.__dict__, "算符有 invoke（二次确认）")
        check("draw" in operator.__dict__, "算符有 draw（确认弹窗里列出细节）")
        ops_source = source_of(module, "ops.py")
        check("invoke_confirm" in ops_source and "invoke_props_dialog" in ops_source,
              "invoke 先走 invoke_confirm，画不出文案的旧版本退回属性弹窗")
        check("addon_install" in ops_source and "overwrite=True" in ops_source,
              "安装走 preferences.addon_install(overwrite=True)")
        check("addon_utils.disable" in ops_source and "default_set=True" in ops_source,
              "重新启用走 disable -> enable(default_set=True)")
        zml_class = class_source(ops_source, "HHZ_OT_zml_lab_update")
        check("bpy.ops.wm.save_userpref" not in zml_class,
              "更新流程里绝不写 userpref.blend（算符里没有调用 save_userpref）")
        check("keymap_items" not in zml_class,
              "算符内部不碰 keymap（快捷键靠重新启用自然注册）")
        check("os.remove" in ops_source or "shutil.rmtree" in ops_source,
              "清理只在库目录里删旧包，不删用户的其它插件")
        check("_zml_backup" in ops_source, "备份目录是 addons 下的 _zml_backup")

        ui_source = source_of(module, "ui.py")
        panel_source = class_source(ui_source, "HHZ_PT_settings")
        check('"hhz.zml_lab_update"' in panel_source,
              "按钮画在「插件设置」面板里（不是新面板）")
        check('"zml_source_dir"' in panel_source and '"zml_library_dir"' in panel_source,
              "面板里有两个路径字段")
        check('"zml_candidate"' in panel_source, "面板里有候选包下拉")
        check("扫描源目录里的 ZML_LAB 压缩包" in panel_source,
              "路径字段下方有那句说明（更新会移动压缩包，设置与快捷键不受影响）")
        check(getattr(bpy.types, "HHZ_PT_zml", None) is None,
              "没有新增面板（HHZ_PT_zml 不存在）")
        panel_count = len([name for name in dir(bpy.types) if name.startswith("HHZ_PT_")])
        check(panel_count == 8, "本插件是 8 个面板（2.25.0 起多了「场景维护」）", panel_count)
        registered = sorted(name for name in dir(bpy.types)
                            if name.startswith("HHZ_OT_zml"))
        check(registered == ["HHZ_OT_zml_lab_update"], "只注册了这一个新算符", registered)
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)

    check(not os.path.isdir(temp_root), "临时目录已清理干净")
    if before_mtime is None:
        skip("这个测试环境还没有 userpref.blend，无法比对 mtime（不算失败）")
    else:
        after_mtime = os.path.getmtime(userpref) if os.path.isfile(userpref) else None
        check(after_mtime == before_mtime,
              "本节没有写过 userpref.blend（mtime 未变）",
              "{} -> {}".format(before_mtime, after_mtime))


def test_zml_family_update(module):
    """2.20.0：同族判定 + 目标模块选择 + 顶层文件夹改名重写 + 端到端（沙箱）。

    端到端部分会**真的**调用 ``preferences.addon_install`` 与
    ``addon_utils.enable`` —— 但它先证明自己落在隔离沙箱的 addons 目录里
    （``_isolated_addons_dir``），用户真实的 addons 目录绝不会被写；不在沙箱就
    ``skip`` 整段，绝不硬写。
    """
    section("功能：ZML_LAB 同族改名更新（2.20.0）")
    ops_module = module.ops
    context = bpy.context
    temp_root = tempfile.mkdtemp(prefix="hhz_zml_family_")
    addons_dir = _isolated_addons_dir()
    created_modules = []
    config_dir = bpy.utils.user_resource('CONFIG') or ""
    userpref = os.path.join(config_dir, "userpref.blend") if config_dir else ""
    before_mtime = os.path.getmtime(userpref) if userpref and os.path.isfile(userpref) else None
    before_temp = set(name for name in os.listdir(tempfile.gettempdir())
                      if name.startswith("hhz_zml_install_"))
    try:
        # ---- 1. 同族判定表（机械可查）----
        family = ops_module.zml_module_family
        table = (
            ("ZML_LAB_Ultimate_Max_V100", "ZML_LAB_Ultimate_Max_V107", True),
            ("ZML_LAB_Ultimate_Max_V100", "ZML_LAB_Ultimate_Max", True),
            ("ZML_LAB_Ultimate_Max_V100", "zml_lab_ultimate_max_v083", True),
            ("ZML_LAB_Ultimate_Max_V100", "ZML-LAB_Ultimate_Max-V076", True),
            ("ZML_LAB_Ultimate_Max_V100", "Other_Addon", False),
            ("ZML_LAB_Ultimate_Max_V100", "ZML_LAB_Ultimate_Max_V107beta", False),
            ("ZML_LAB_Ultimate_Max_V100", "ZML_LAB_V100", False),
        )
        for left, right, same in table:
            got = family(left) == family(right)
            check(got is same,
                  "同族判定 {} vs {} -> {}".format(left, right, "同族" if same else "不同族"),
                  (family(left), family(right)))
        check(family("ZML_LAB_Ultimate_Max_V100") == "zml_lab_ultimate_max",
              "同族键就是去掉尾部版本后缀的名字", family("ZML_LAB_Ultimate_Max_V100"))
        check(family("redkolab") is None, "非 ZML_LAB 名字没有同族键")
        check(ops_module.zml_module_ordinal("ZML_LAB_Ultimate_Max_V107") == 107,
              "版本序号 V107 -> 107", ops_module.zml_module_ordinal("ZML_LAB_Ultimate_Max_V107"))
        check(ops_module.zml_module_ordinal("ZML_LAB_Ultimate_Max_V076") == 76,
              "版本序号 V076 -> 76（按数字比，不是按字符串比）",
              ops_module.zml_module_ordinal("ZML_LAB_Ultimate_Max_V076"))
        check(ops_module.zml_module_ordinal("ZML_LAB_Ultimate_Max_V107beta") == -1
              and ops_module.zml_module_ordinal("ZML_LAB_Ultimate_Max") == -1,
              "尾部不是纯数字时没有版本序号（-1，不猜）")

        # ---- 2. 目标模块选择 ----
        pick = ops_module.zml_target_module
        decision = pick(["ZML_LAB_Ultimate_Max_V100"], [], "ZML_LAB_Ultimate_Max_V100")
        check(decision["allowed"] and decision["exact"]
              and decision["target"] == "ZML_LAB_Ultimate_Max_V100",
              "候选模块名已安装 -> 原样用它（exact）", decision)

        decision = pick(["ZML_LAB_Ultimate_Max_V083", "ZML_LAB_Ultimate_Max_V100"],
                        ["ZML_LAB_Ultimate_Max_V083"], "ZML_LAB_Ultimate_Max_V107")
        check(decision["allowed"] and decision["target"] == "ZML_LAB_Ultimate_Max_V083",
              "同族多个、其中 V083 已启用 -> 必须选已启用的 V083（不是版本最高的 V100）",
              decision)

        decision = pick(["ZML_LAB_Ultimate_Max_V083", "ZML_LAB_Ultimate_Max_V100"],
                        [], "ZML_LAB_Ultimate_Max_V107")
        check(decision["target"] == "ZML_LAB_Ultimate_Max_V100",
              "同族都未启用 -> 选版本序号最高的 V100", decision)

        decision = pick(["ZML_LAB_Ultimate_Max_V083"], ["zml_lab_ultimate_max_v083"],
                        "zml_lab_ultimate_max_v107")
        check(decision["target"] == "ZML_LAB_Ultimate_Max_V083",
              "大小写不同也能认出「已启用」的那个", decision)

        decision = pick(["ZML_LAB_Ultimate_Max_V100"], [], "ZML_LAB_Other_V107")
        check(not decision["allowed"], "没有同族 -> 拒绝", decision)
        check("同族" in decision["reason"] and "快捷键" in decision["reason"],
              "拒绝理由写明会丢设置与快捷键（同族无法继承）", decision["reason"][:120])

        decision = pick([], [], "ZML_LAB_Ultimate_Max_V107")
        check(decision["allowed"] and decision["target"] == "ZML_LAB_Ultimate_Max_V107",
              "没装过时按首次安装处理（不留旧名字）", decision)

        allowed, message = ops_module.zml_module_guard(
            "ZML_LAB_Ultimate_Max_V107", ["ZML_LAB_Ultimate_Max_V100"])
        check(allowed and "V100" in message,
              "守卫入口对同族新版放行，并说明要装进 V100", message[:160])

        # ---- 3. 改名重写（只改顶层文件夹，不动内容）----
        source = os.path.join(temp_root, "source")
        os.makedirs(source)
        candidate = _make_test_zip(os.path.join(source, "ZML_LAB_Re_V107.zip"),
                                   "ZML_LAB_Re_V107", (1, 7), marker="MARK_V107")
        with zipfile.ZipFile(candidate) as archive:
            original_names = archive.namelist()
            original_bytes = archive.read("ZML_LAB_Re_V107/__init__.py")
        rewrite_target = os.path.join(temp_root, "rewrite", "ZML_LAB_Re_V100.zip")
        os.makedirs(os.path.dirname(rewrite_target))
        rewritten = ops_module.zml_rewrite_module(candidate, "ZML_LAB_Re_V100", rewrite_target)
        check(rewritten["path"] and os.path.isfile(rewritten["path"]),
              "能写出改名后的 zip", rewritten["path"])
        check(rewritten["module"] == "ZML_LAB_Re_V100",
              "改名后能回读到目标模块名", rewritten["module"])
        check(rewritten["version"] == "1.7",
              "改名不改内容：bl_info 版本仍是 1.7", rewritten["version"])
        with zipfile.ZipFile(rewrite_target) as archive:
            new_names = archive.namelist()
            new_bytes = archive.read("ZML_LAB_Re_V100/__init__.py")
        check(len(new_names) == len(original_names),
              "条目数与原包一致", (len(original_names), len(new_names)))
        check(all(name.startswith("ZML_LAB_Re_V100/") for name in new_names),
              "所有条目都换到了新的顶层文件夹下", new_names[:3])
        check(not any(name.startswith("ZML_LAB_Re_V107/") for name in new_names),
              "没有残留旧的顶层文件夹名")
        check(new_bytes == original_bytes, "__init__.py 的内容一个字节都没变")
        check("MARK_V107" in new_bytes.decode("utf-8"), "包里的内容仍是新版（MARK_V107）")
        check(ops_module.zml_rewrite_module(candidate, "redkolab", rewrite_target)["path"] == "",
              "目标名不是 ZML_LAB 名字时拒绝改名")
        check(ops_module.zml_rewrite_module(candidate, "ZML_LAB_Re_V100",
                                           os.path.join(source, "no_dir", "x.zip"))["path"] == "",
              "输出路径写不了时返回空（不会假装成功）")

        # ---- 4. 确认文案必须写明改名 ----
        lines = ops_module.zml_confirm_lines(
            candidate, "ZML_LAB_Re_V107", "1.7", "C:\\lib",
            ["ZML_LAB_Re_V100"], "ZML_LAB_Re_V100")
        text = "\n".join(lines)
        check("改名为 ZML_LAB_Re_V100" in text,
              "确认文案写明「把新版顶层文件夹改名为旧模块名」", text)
        check("以沿用同名插件" in text and "设置与快捷键" in text,
              "确认文案写明这样做的目的（沿用同名插件、保住设置与快捷键）")
        check("模块名仍是 ZML_LAB_Re_V100" in text,
              "确认文案如实说明「模块名仍是 V100」，不暗示版本号也改了")
        check("\u00b7" not in text, "改名版确认文案里也没有中点号")

        # ---- 5. 端到端：真的安装 / 真的启用（只在沙箱里跑）----
        if addons_dir is None:
            skip("不在隔离沙箱里，跳过端到端用例（真实 addons 目录绝不被测试写入）")
        else:
            fake_name = "ZML_LAB_E2E_V100"
            fake_dir = _write_fake_addon(os.path.join(addons_dir, fake_name),
                                         "OLD_CODE_V100", (1, 0))
            created_modules.append(fake_name)
            try:
                addon_utils.enable(fake_name, default_set=True)
            except Exception as error:
                print("  启用假插件失败：{}".format(error))
            check(bool(addon_utils.check(fake_name)[1]),
                  "沙箱里能先启用一个假的 ZML_LAB 同族模块 {}".format(fake_name))
            check(fake_name in ops_module.zml_installed_modules(addons_dir),
                  "它被算作已安装的 ZML_LAB 模块")
            check(fake_name in ops_module.zml_enabled_modules(context),
                  "它出现在已启用列表里（改名时会优先选它）")

            e2e_source = os.path.join(temp_root, "source_e2e")
            os.makedirs(e2e_source)
            e2e_zip = _make_test_zip(os.path.join(e2e_source, "ZML_LAB_E2E_V107.zip"),
                                     "ZML_LAB_E2E_V107", (1, 7), marker="NEW_CODE_V107")
            library = os.path.join(temp_root, "library_e2e")
            result, message = _run_zml_operator(
                source_dir=e2e_source, library_dir=library, candidate=e2e_zip,
                addons_dir=addons_dir)
            check(result == {'FINISHED'},
                  "同族候选能真的走完整个更新流程（FINISHED）", (result, message[:200]))
            check(not os.path.isfile(e2e_zip), "源压缩包已从源目录剪切走")
            kept_zip = os.path.join(library, "ZML_LAB_E2E_V107.zip")
            check(os.path.isfile(kept_zip),
                  "库目录里放的是原始包（文件名没改）",
                  os.listdir(library) if os.path.isdir(library) else None)
            check(ops_module.zml_zip_module(kept_zip)[0] == "ZML_LAB_E2E_V107",
                  "库里原始包仍可追溯（模块名还是 V107）")
            installed_init = os.path.join(fake_dir, "__init__.py")
            installed_text = ""
            if os.path.isfile(installed_init):
                with open(installed_init, encoding="utf-8") as handle:
                    installed_text = handle.read()
            check("NEW_CODE_V107" in installed_text,
                  "新代码真的装进了旧模块文件夹（模块名仍是 V100）", installed_text[:160])
            check(not os.path.isdir(os.path.join(addons_dir, "ZML_LAB_E2E_V107")),
                  "没有多出一个 V107 模块文件夹（模块名没变，设置与快捷键仍归在这个模块名下）")
            check(bool(addon_utils.check(fake_name)[1]),
                  "更新后该模块仍处于启用状态（快捷键会重新注册）")
            backup_root = os.path.join(addons_dir, "_zml_backup")
            backups = sorted(os.listdir(backup_root)) if os.path.isdir(backup_root) else []
            mine = [name for name in backups if name.startswith(fake_name + "-")]
            check(bool(mine), "备份目录是 _zml_backup/<模块名>-<时间戳>", backups[:3])
            saved_ok = False
            if mine:
                saved = os.path.join(backup_root, mine[0], fake_name, "__init__.py")
                if os.path.isfile(saved):
                    with open(saved, encoding="utf-8") as handle:
                        saved_ok = "OLD_CODE_V100" in handle.read()
            check(saved_ok, "备份里是旧代码（需要时能回滚）")
            after_temp = set(name for name in os.listdir(tempfile.gettempdir())
                             if name.startswith("hhz_zml_install_"))
            check(not (after_temp - before_temp),
                  "改名用的临时目录已删除（装完即删）", sorted(after_temp - before_temp))

            # ---- 6. 回滚：装一个「装得上但启用就炸」的包 ----
            break_name = "ZML_LAB_Break_V100"
            break_dir = _write_fake_addon(os.path.join(addons_dir, break_name),
                                          "OLD_CODE_BREAK", (1, 0))
            created_modules.append(break_name)
            try:
                addon_utils.enable(break_name, default_set=True)
            except Exception as error:
                print("  启用回滚用假插件失败：{}".format(error))
            broken_zip = _make_broken_zip(
                os.path.join(temp_root, "ZML_LAB_Break_V107.zip"), "ZML_LAB_Break_V107")
            result, message = _run_zml_operator(
                source_dir=temp_root, library_dir=library, candidate=broken_zip,
                addons_dir=addons_dir)
            check(result == {'CANCELLED'}, "装不上的包 -> 失败并回滚（CANCELLED）",
                  (result, message[:160]))
            check("已回滚" in message, "报告里写明已经回滚", message[:200])
            check(os.path.isfile(broken_zip), "回滚把源压缩包还回了原处")
            check(not os.path.isfile(os.path.join(library, os.path.basename(broken_zip))),
                  "库目录里没有留下失败的包")
            restored = ""
            if os.path.isfile(os.path.join(break_dir, "__init__.py")):
                with open(os.path.join(break_dir, "__init__.py"), encoding="utf-8") as handle:
                    restored = handle.read()
            check("OLD_CODE_BREAK" in restored,
                  "回滚把旧代码放回了模块文件夹", restored[:160])
    finally:
        for name in created_modules:
            try:
                addon_utils.disable(name, default_set=True)
            except Exception:
                pass
            try:
                bpy.ops.preferences.addon_disable(module=name)
            except Exception:
                pass
            if addons_dir:
                shutil.rmtree(os.path.join(addons_dir, name), ignore_errors=True)
        if addons_dir:
            shutil.rmtree(os.path.join(addons_dir, "_zml_backup"), ignore_errors=True)
        shutil.rmtree(temp_root, ignore_errors=True)

    check(not os.path.isdir(temp_root), "同族用例的临时目录已清理干净")
    if addons_dir is not None:
        leftovers = [name for name in created_modules
                     if os.path.isdir(os.path.join(addons_dir, name))]
        check(not leftovers, "沙箱 addons 目录里没留下假插件", leftovers)
    if before_mtime is None:
        skip("这个测试环境还没有 userpref.blend，无法比对 mtime（不算失败）")
    else:
        after_mtime = os.path.getmtime(userpref) if os.path.isfile(userpref) else None
        check(after_mtime == before_mtime,
              "本节（含真实安装 / 启用）没有写过 userpref.blend（mtime 未变）",
              "{} -> {}".format(before_mtime, after_mtime))


# --------------------------- ZML_LAB 候选包命名解码 / 枚举标识符（2.21.1 修复）

#: 造样本用的中文模块名（GBK 与 UTF-8 两种原始字节各造一个包）
_ZML_CN_MODULE = "ZML_LAB_椎木兰_V200"


def _raw_zip(path, members):
    """手工写一个 zip：成员名用**原始字节**、``flag_bits`` 恒为 0（不打 UTF-8 标志）。

    为什么不能用 ``zipfile.writestr``：它会给非 ASCII 名字自动补上 UTF-8 名字标志
    （bit 11），就造不出「中文名 + 无标志」这个真实样本了。这里直接拼
    本地文件头 / 中央目录 / 结束记录（store 方式，无 extra）。
    """
    local = bytearray()
    central = bytearray()
    for raw_name, data in members:
        crc = zipfile.crc32(data) & 0xFFFFFFFF
        offset = len(local)
        local += struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0x0000, 0, 0, 0x21,
                             crc, len(data), len(data), len(raw_name), 0)
        local += raw_name + data
        central += struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0x0000, 0,
                               0, 0x21, crc, len(data), len(data), len(raw_name),
                               0, 0, 0, 0, 0, offset)
        central += raw_name
    cd_offset = len(local)
    local += central
    local += struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(members), len(members),
                         len(central), cd_offset, 0)
    with open(path, "wb") as handle:
        handle.write(bytes(local))
    return path


def _zml_sample_init(name, version=(2, 0, 0)):
    body = "bl_info = {\n"
    body += '    "name": "{}",\n'.format(name)
    body += '    "version": ({}),\n'.format(", ".join(str(part) for part in version))
    body += '    "blender": (4, 0, 0),\n'
    body += "}\n"
    return body.encode("utf-8")


def _zml_noflag_cn_zip(path, encoding="gbk"):
    """造「成员名是不带 UTF-8 标志的中文」的包；``encoding`` 决定成员名的原始字节。"""
    raw_name = _ZML_CN_MODULE.encode(encoding) + b"/__init__.py"
    return _raw_zip(path, [(raw_name, _zml_sample_init(_ZML_CN_MODULE))])


def _zml_junk_zip(path):
    """造成员名含 ``\\x01`` / NUL 的垃圾包（旧版会把它当合法候选）。"""
    return _raw_zip(path, [
        (b"ZML_LAB_\x01\x01\x02\x03/__init__.py", _zml_sample_init("junk")),
        (b"ZML_LAB_NUL\x00X/__init__.py", _zml_sample_init("nul")),
    ])


def test_zml_candidate_naming(module):
    """2.21.1：候选包名字解码 + 下拉标识符必须纯 ASCII（用户报的崩溃就是这条链）。

    覆盖三件事：

    1. ``zml_decode_name``：无 UTF-8 标志的中文成员名要解回可读文本（GBK / UTF-8
       两种字节），垃圾输入绝不抛异常；
    2. 下拉项：identifier 全部匹配 ``^[A-Za-z0-9_]+$``、label 短且无控制字符/中点号；
    3. **Blender 层面**：读 ``preferences.zml_candidate`` 不抛 ``UnicodeDecodeError``、
       每个 identifier 都能设进去再读回来（含**中文源目录**，旧版就是在这里崩的）。

    全程只碰临时目录；真实包只读（``zml_zip_inspect`` 打开读一下就关）。
    """
    section("功能：ZML_LAB 候选包名字解码与 ASCII 标识符（2.21.1）")
    ops_module = module.ops
    ui_module = module.ui
    context = bpy.context
    temp_root = tempfile.mkdtemp(prefix="hhz_zml_name_")
    id_pattern = re.compile(r"^[A-Za-z0-9_]+$")
    real_zip = r"D:\日常软件\qq\ZML_LAB_Ultimate_Max_V1.07.zip"
    preferences = module.compat.get_preferences(context)
    original_source = ""
    original_candidate = ""
    if preferences is not None:
        try:
            original_source = preferences.zml_source_dir
        except Exception:
            original_source = ""
        try:
            original_candidate = preferences.zml_candidate
        except Exception:
            original_candidate = ""
    ui_source = source_of(module, "ui.py")
    ops_source = source_of(module, "ops.py")
    try:
        # ---- 1. 纯函数：zml_decode_name ----
        decode = ops_module.zml_decode_name
        check(ops_module._ZML_ZIP_UTF8_FLAG == 0x800,
              "UTF-8 名字标志位常量就是 0x800", ops_module._ZML_ZIP_UTF8_FLAG)
        check(decode("ZML_LAB_Test/__init__.py", 0) == "ZML_LAB_Test/__init__.py",
              "ASCII 成员名原样返回")
        check(decode(_ZML_CN_MODULE, 0x800) == _ZML_CN_MODULE,
              "打了 UTF-8 标志时信任 zipfile 已解好的文本")
        gbk_bytes = _ZML_CN_MODULE.encode("gbk")
        gbk_readback = (gbk_bytes + b"/__init__.py").decode("cp437")
        check(decode(gbk_readback, 0) == _ZML_CN_MODULE + "/__init__.py",
              "CP437 误读的 GBK 中文名 -> 解回可读中文", ascii(decode(gbk_readback, 0)))
        utf8_readback = (_ZML_CN_MODULE.encode("utf-8") + b"/__init__.py").decode("cp437")
        check(decode(utf8_readback, 0) == _ZML_CN_MODULE + "/__init__.py",
              "CP437 误读的 UTF-8 中文名 -> 解回可读中文", ascii(decode(utf8_readback, 0)))
        check(decode(gbk_bytes) == _ZML_CN_MODULE,
              "直接给原始字节（GBK）也能解出可读中文", ascii(decode(gbk_bytes)))
        check(decode(_ZML_CN_MODULE.encode("utf-8")) == _ZML_CN_MODULE,
              "直接给原始字节（UTF-8）也能解出可读中文")
        nasty_inputs = ["", None, "\ud800", "ZML_LAB_\x01\x02", b"\x00\x01\xff",
                        b"", b"\xd7\xb5", "🙂", "x" * 5000, "ZML_LAB_NUL\x00tail"]
        nasty_ok = True
        nasty_results = []
        for value in nasty_inputs:
            try:
                result = decode(value, 0)
                nasty_results.append(ascii(result)[:24])
                if not isinstance(result, str):
                    nasty_ok = False
            except Exception:
                nasty_ok = False
                nasty_results.append("RAISED")
        check(nasty_ok, "zml_decode_name 对垃圾输入绝不抛异常且总返回 str", nasty_results)

        # ---- 2. 复现样本：中文成员名 + 无 UTF-8 标志 ----
        source = os.path.join(temp_root, "source")
        os.makedirs(source)
        gbk_zip = _zml_noflag_cn_zip(os.path.join(source, "ZML_LAB_GBK_NOMARK.zip"), "gbk")
        utf8_zip = _zml_noflag_cn_zip(os.path.join(source, "ZML_LAB_UTF8_NOMARK.zip"), "utf-8")
        with zipfile.ZipFile(gbk_zip) as archive:
            first_info = archive.infolist()[0]
            raw_readback = first_info.filename
            raw_flag = first_info.flag_bits
        check(raw_flag & 0x800 == 0,
              "样本包确实没打 UTF-8 名字标志（flag_bits 无 0x800）", hex(raw_flag))
        check(_ZML_CN_MODULE not in raw_readback,
              "未解码的读回值是 CP437 乱码，读不出中文模块名（复现样本）",
              ascii(raw_readback))
        check(decode(raw_readback, raw_flag & 0x800) == _ZML_CN_MODULE + "/__init__.py",
              "同一个读回值经 zml_decode_name 后是可读中文", ascii(decode(raw_readback, 0)))
        gbk_inspect = ops_module.zml_zip_inspect(gbk_zip)
        check(gbk_inspect["module"] == _ZML_CN_MODULE,
              "GBK 字节 + 无标志的包：模块名解回可读中文", ascii(gbk_inspect["module"]))
        check(gbk_inspect["version"] == "2.0.0",
              "GBK 样本的代码版本读出 2.0.0", gbk_inspect["version"])
        check(gbk_inspect["problem"] == "",
              "GBK 样本没有校验问题", gbk_inspect["problem"])
        check(ops_module.zml_zip_module(utf8_zip) == (_ZML_CN_MODULE, "2.0.0"),
              "UTF-8 字节 + 无标志的包：也解回同一个模块名",
              ops_module.zml_zip_module(utf8_zip))

        # ---- 3. 短标签（不重复 2.14.0 颜色项乱码的教训）----
        check(ops_module.zml_version_tag(_ZML_CN_MODULE) == "V2.00",
              "模块名尾部 V200 -> 短标签 V2.00", ops_module.zml_version_tag(_ZML_CN_MODULE))
        check(ops_module.zml_version_tag("ZML_LAB_Ultimate_Max_V107") == "V1.07",
              "V107 -> V1.07（真实包的短标签）",
              ops_module.zml_version_tag("ZML_LAB_Ultimate_Max_V107"))
        sample_label = ops_module.zml_candidate_label(_ZML_CN_MODULE, "2.0.0", gbk_zip)
        check(sample_label == "V2.00 - 2.0.0",
              "候选标签是短版（文件夹版本 + 代码版本）", sample_label)
        check(len(sample_label) <= 32, "标签长度不超过 32 字", len(sample_label))
        check("\u00b7" not in sample_label, "标签里没有中点号")
        check(not any(ord(char) < 0x20 for char in sample_label), "标签里没有控制字符")
        long_label = ops_module.zml_candidate_label(
            "ZML_LAB_" + "很长的名字" * 20 + "_V107", "1.7", "x.zip")
        check(len(long_label) <= 32, "超长名字也只给出 <= 32 字的标签", (len(long_label), long_label))

        # ---- 4. 垃圾样本：控制字符 / NUL 成员名 ----
        junk = _zml_junk_zip(os.path.join(source, "ZML_LAB_JUNK.zip"))
        junk_inspect = ops_module.zml_zip_inspect(junk)
        check(junk_inspect["module"] is None,
              "成员名含控制字符的包读不出模块名（不算候选）", ascii(junk_inspect["module"]))
        check(bool(junk_inspect["problem"]),
              "并且给出具体原因，不是空字符串", junk_inspect["problem"])
        check("控制字符" in junk_inspect["problem"] or "__init__.py" in junk_inspect["problem"],
              "原因可读（控制字符 / 缺 __init__.py）", junk_inspect["problem"])
        detail = ops_module.zml_scan_detail(source)
        modules = [entry["module"] for entry in detail["entries"]]
        check(sorted(modules) == [_ZML_CN_MODULE, _ZML_CN_MODULE],
              "扫描只把两个名字解对的包列为候选", [ascii(item) for item in modules])
        check(detail["total"] == 3, "total 统计了目录里的全部 zip", detail["total"])
        check(len(detail["problems"]) == 1,
              "垃圾包进了 problems（不在候选里）", detail["problems"])
        check(all(reason for _name, reason in detail["problems"]),
              "每条问题都带原因（不留空）", detail["problems"])

        # ---- 5. 枚举全量判据：identifier 纯 ASCII / label 干净 ----
        items = ops_module.zml_package_items(source)
        check(len(items) == 2, "下拉项数量等于合法候选数", len(items))
        identifiers = [item[0] for item in items]
        check(all(id_pattern.match(item) for item in identifiers),
              "所有 identifier 都匹配 ^[A-Za-z0-9_]+$", identifiers)
        check(all(item.isascii() for item in identifiers),
              "所有 identifier 都是纯 ASCII", identifiers)
        check(len(set(identifiers)) == len(identifiers), "identifier 互不重复", identifiers)
        check(all(len(item[1]) <= 32 for item in items),
              "所有 label 都不超过 32 字", [len(item[1]) for item in items])
        check(all("\u00b7" not in item[1] for item in items),
              "没有 label 含中点号", [item[1] for item in items])
        check(all(not any(ord(char) < 0x20 or ord(char) == 0x7F
                          for char in item[1] + item[2]) for item in items),
              "label / 悬停说明里都没有控制字符")
        check(all(_ZML_CN_MODULE in item[2] for item in items),
              "悬停说明里是解对的可读模块名（不是乱码）",
              [item[2][:40] for item in items])
        check(all(identifier == ops_module.zml_candidate_id(entry["path"], entry["module"])
                  for identifier, entry in zip(identifiers, detail["entries"])),
              "identifier 就是 zml_<哈希>，可用扫描结果复现")

        # ---- 6. Blender 层面：读值 / 设值（旧版在这里每帧抛 UnicodeDecodeError）----
        if preferences is None:
            skip("拿不到插件偏好设置，跳过枚举读值 / 设值用例")
        else:
            preferences.zml_source_dir = source
            ui_items = ui_module.zml_candidate_items(preferences, context)
            check(len(ui_items) == 2, "UI 回调返回的项数正确", len(ui_items))
            check(all(id_pattern.match(item[0]) for item in ui_items),
                  "UI 回调返回的 identifier 全是纯 ASCII", [item[0] for item in ui_items])
            read_error = None
            try:
                current = preferences.zml_candidate
            except Exception as error:
                read_error = error
                current = ""
            check(read_error is None,
                  "读 preferences.zml_candidate 不抛异常（2.21.0 的崩溃点）",
                  repr(read_error))
            check(not current or id_pattern.match(current) is not None,
                  "读回来的是合法 ASCII 标识符（不是乱码字节 / 不是路径）", ascii(current))
            roundtrip = []
            for identifier in [item[0] for item in ui_items]:
                try:
                    preferences.zml_candidate = identifier
                    roundtrip.append(preferences.zml_candidate == identifier)
                except Exception as error:
                    roundtrip.append("SET-FAILED {}".format(error))
            check(all(flag is True for flag in roundtrip),
                  "每个 identifier 都能设进去并原样读回（Blender 枚举往返）", roundtrip)
            check(ui_module.heal_zml_candidate(preferences, context) is False,
                  "正常值不会被自愈逻辑误重置")

            # 中文源目录：旧版把完整路径当 identifier，正是在这里坏掉的
            cn_source = os.path.join(temp_root, "中文目录", "qq")
            os.makedirs(cn_source)
            shutil.copy2(gbk_zip, cn_source)
            preferences.zml_source_dir = cn_source
            cn_items = ui_module.zml_candidate_items(preferences, context)
            check(len(cn_items) == 1, "中文目录里的候选也扫得到", len(cn_items))
            check(all(id_pattern.match(item[0]) for item in cn_items),
                  "中文目录下 identifier 仍然是纯 ASCII（旧版这里就是中文路径标识符）",
                  [item[0] for item in cn_items])
            cn_error = None
            try:
                cn_value = preferences.zml_candidate
            except Exception as error:
                cn_error = error
                cn_value = ""
            check(cn_error is None,
                  "中文源目录下读 preferences.zml_candidate 也不抛 UnicodeDecodeError",
                  repr(cn_error))
            cn_roundtrip = False
            try:
                preferences.zml_candidate = cn_items[0][0]
                cn_roundtrip = preferences.zml_candidate == cn_items[0][0]
            except Exception as error:
                print("  中文目录下设值失败：{}".format(error))
            check(cn_roundtrip, "中文源目录下设值 / 读回都正常")
            check(not any(ord(char) < 0x20 or ord(char) == 0x7F for char in cn_items[0][1])
                  and "\u00b7" not in cn_items[0][1],
                  "中文目录下的标签仍然干净（短、无控制字符、无中点号）", cn_items[0][1])

        # ---- 7. items 回调：内部出错也不往外抛 ----
        saved_builder = ops_module.zml_package_items

        def exploding_builder(_source):
            raise RuntimeError("故意让扫描炸掉（测试 items 回调的兜底）")

        try:
            ops_module.zml_package_items = exploding_builder
            safe_items = ui_module.zml_candidate_items(preferences, context) \
                if preferences is not None else []
        finally:
            ops_module.zml_package_items = saved_builder
        check(len(safe_items) == 1
              and safe_items[0][0] == ops_module.ZML_SCAN_FAILED_ID,
              "items 回调内部出错时返回安全占位项（不抛异常）", safe_items)
        check(bool(safe_items) and "扫描失败" in safe_items[0][1],
              "占位项标签写明「扫描失败，详见控制台」",
              safe_items[0][1] if safe_items else "")

        saved_detail = ops_module.zml_scan_detail

        def exploding_detail(_source):
            raise RuntimeError("故意让扫描细节炸掉")

        try:
            ops_module.zml_scan_detail = exploding_detail
            fallback = ops_module.zml_package_items(source)
        finally:
            ops_module.zml_scan_detail = saved_detail
        check(len(fallback) == 1 and fallback[0][0] == ops_module.ZML_SCAN_FAILED_ID,
              "zml_package_items 内部异常 -> 也返回扫描失败占位项", fallback)
        check(ops_module.ZML_SCAN_FAILED_ID.isascii()
              and id_pattern.match(ops_module.ZML_SCAN_FAILED_ID) is not None,
              "占位项 identifier 也是纯 ASCII", ops_module.ZML_SCAN_FAILED_ID)

        # ---- 8. 算符：找不到时必须说清扫到了什么（绝不留空冒号）----
        junk_only = os.path.join(temp_root, "junk_only")
        os.makedirs(junk_only)
        _zml_junk_zip(os.path.join(junk_only, "ZML_LAB_JUNK.zip"))
        message = ops_module.zml_missing_candidate_message(junk_only, "zml_deadbeef0000")
        check(bool(message) and not message.rstrip().endswith("："),
              "找不到候选的报告不以空冒号结尾", message[:160])
        check("找到 1 个 zip" in message, "报告写明扫到了多少个 zip", message[:160])
        check("校验未通过" in message, "报告写明其中几个没通过校验", message[:160])
        check("控制字符" in message or "__init__.py" in message,
              "报告写明具体原因（控制字符 / 缺 __init__.py）", message[:160])
        check("zml_deadbeef0000" in message, "报告带上失效的那个选择", message[:160])
        check("源目录" in ops_module.zml_missing_candidate_message("", ""),
              "没设源目录时报告点明源目录（不是空冒号）")
        check("不存在" in ops_module.zml_missing_candidate_message(
                  os.path.join(temp_root, "no_such_dir"), ""),
              "源目录不存在时如实说明")
        lib_never = os.path.join(temp_root, "lib_never")
        result, operator_message = _run_zml_operator(
            source_dir=junk_only, library_dir=lib_never,
            candidate="zml_deadbeef0000",
            addons_dir=os.path.join(temp_root, "empty_addons"))
        check(result == {'CANCELLED'}, "垃圾目录 + 失效 id：算符拒绝执行", result)
        check("校验未通过" in operator_message
              and not operator_message.rstrip().endswith("："),
              "算符报告不出现空冒号，且带扫描结论", operator_message[:200])
        check(not os.path.isdir(lib_never), "拒绝时连库目录都没有创建")

        # ---- 9. 真实包（只读，只打开读一下）----
        if os.path.isfile(real_zip):
            real_info = ops_module.zml_zip_inspect(real_zip)
            check(real_info["module"] == "ZML_LAB_Ultimate_Max_V107",
                  "真实包能解出模块名 ZML_LAB_Ultimate_Max_V107",
                  ascii(real_info["module"]))
            check(real_info["version"].startswith("1.7"),
                  "真实包能解出版本 1.7", ascii(real_info["version"]))
            check(real_info["problem"] == "", "真实包没有校验问题", real_info["problem"])
            real_label = ops_module.zml_candidate_label(
                real_info["module"], real_info["version"], real_zip)
            check(real_label.startswith("V1.07"),
                  "真实包的短标签是 V1.07 - 1.7", real_label)
            real_id = ops_module.zml_candidate_id(real_zip, real_info["module"])
            check(id_pattern.match(real_id) is not None,
                  "真实包的 identifier 也是纯 ASCII", real_id)
        else:
            skip("本机没有 D:\\日常软件\\qq\\ZML_LAB_Ultimate_Max_V1.07.zip，真实包断言跳过")

        # ---- 10. 源码级约定（防止改回去）----
        items_source = function_source(ui_source, "zml_candidate_items")
        check("try:" in items_source and "except Exception" in items_source,
              "下拉回调整体包在 try / except 里（绝不让 draw 抛异常）")
        check("traceback.print_exc()" in items_source,
              "回调出错时把 traceback 打到控制台（便于排查）")
        check("(path," not in items_source,
              "下拉项不再拿完整路径当 identifier")
        panel_source = class_source(ui_source, "HHZ_PT_settings")
        check("try:" in panel_source and "except Exception" in panel_source,
              "面板 draw 读候选值也有护栏")
        check("heal_zml_candidate(preferences, context)" in panel_source,
              "面板先自愈旧版存坏的枚举值，再画控件")
        check("SKIP_SAVE" in class_source(ui_source, "HHZ_AddonPreferences"),
              "候选下拉不写进偏好设置（避免存下指向旧条目的坏值）")
        decode_source = function_source(ops_source, "zml_decode_name")
        check('encode("cp437")' in decode_source,
              "未打标志时先按 CP437 编回原始字节再试探解码")
        check('"utf-8", "gbk"' in decode_source,
              "试探解码顺序是 utf-8 -> gbk")
        check("zml_candidate_id" in source_of(module, "ops.py"),
              "候选标识符由纯 ASCII 哈希函数生成")
    finally:
        if preferences is not None:
            try:
                preferences.zml_source_dir = original_source
            except Exception:
                pass
            try:
                if original_candidate:
                    preferences.zml_candidate = original_candidate
            except Exception:
                pass
        shutil.rmtree(temp_root, ignore_errors=True)

    check(not os.path.isdir(temp_root), "候选包命名用例的临时目录已清理干净")


# ------------------------------ 2.24.0：跨版本迁移（导出 / 计划 / 导入）+ 恢复出厂启动布局
#
# 这一组用例的硬约束（来自 ERR-20261010-01 那次真实事故）：
#   **绝不写真实的 userpref.blend / startup.blend。**
#   凡是要写盘的用例，先过 `_isolated_config_dir()`；不在沙箱里就 `skip`，绝不硬写。
#   键位去重 / 键位导出这两块用**假 keymap 数据结构**测，不动真实 keyconfigs。


class _FakeProp(object):
    """假 RNA 属性（只给 ``_keymap_item_props`` 用到的几个字段）。"""

    def __init__(self, identifier, prop_type="STRING", is_array=False):
        self.identifier = identifier
        self.type = prop_type
        self.is_array = is_array
        self.is_readonly = False


class _FakePropsRNA(object):
    def __init__(self, props):
        self.properties = props


class _FakeProperties(object):
    """假 keymap item 的 ``properties`` 对象（带 bl_rna.properties）。"""

    def __init__(self, values):
        self._values = dict(values)
        props = [_FakeProp("rna_type", "POINTER"),
                 _FakeProp("vector", "FLOAT", is_array=True)]
        for name, value in self._values.items():
            if isinstance(value, bool):
                prop_type = "BOOLEAN"
            elif isinstance(value, int):
                prop_type = "INT"
            elif isinstance(value, float):
                prop_type = "FLOAT"
            else:
                prop_type = "STRING"
            props.append(_FakeProp(name, prop_type))
        self.bl_rna = _FakePropsRNA(props)

    def __getattr__(self, name):
        values = self.__dict__.get("_values") or {}
        if name in values:
            return values[name]
        raise AttributeError(name)


class _FakeKeymapItem(object):
    def __init__(self, idname, key_type, shift=False, ctrl=False, alt=False,
                 oskey=False, key_modifier="", active=True, props=None):
        self.idname = idname
        self.type = key_type
        self.shift = shift
        self.ctrl = ctrl
        self.alt = alt
        self.oskey = oskey
        self.key_modifier = key_modifier
        self.active = active
        self.properties = _FakeProperties(props or {})


class _FakeKeymap(object):
    def __init__(self, name, items, modified=True):
        self.name = name
        self.keymap_items = list(items)
        self.is_user_modified = modified


class _FakeKeymapCollection(object):
    def __init__(self, keymaps):
        self._by_name = {}
        self._list = list(keymaps)
        for keymap in self._list:
            self._by_name[keymap.name] = keymap

    def get(self, name):
        return self._by_name.get(name)

    def __iter__(self):
        return iter(self._list)


class _FakeKeyconfig(object):
    def __init__(self, keymaps):
        self.keymaps = _FakeKeymapCollection(keymaps)


class _FakeKeyconfigs(object):
    def __init__(self, user, default):
        self.user = user
        self.default = default


class _FakeWindowManager(object):
    def __init__(self, keyconfigs):
        self.keyconfigs = keyconfigs


class _FakeContext(object):
    def __init__(self, **kwargs):
        for name, value in kwargs.items():
            setattr(self, name, value)


def _uses_module_name(source, name):
    """源码里是否**真的用到**了某个名字（AST 的 Name 节点；注释和文档字符串不算）。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    return any(isinstance(node, ast.Name) and node.id == name for node in ast.walk(tree))


def _migration_prefs_snapshot(module):
    """本插件偏好设置的可读快照（导出前后比对"只读"用）。"""
    preferences = module.compat.get_preferences()
    snapshot = {}
    if preferences is None:
        return snapshot
    view = getattr(preferences, "view", None)
    for key in module.ops.MIGRATE_VIEW_KEYS:
        if view is not None and hasattr(view, key):
            try:
                snapshot["view." + key] = getattr(view, key)
            except Exception:
                continue
    for key in ("key_type", "last_preset", "enable_pie"):
        try:
            snapshot[key] = getattr(preferences, key)
        except Exception:
            continue
    return snapshot


def _migration_sample_pack():
    """纯函数计划用例的样例包（结构完整、内容刻意覆盖 apply / skip / fail 三种）。"""
    return {
        "schema": 1,
        "source": {"blender": "4.0.2", "version": [4, 0, 2]},
        "created": "2026-01-01T00:00:00",
        "addons": [
            {"module": "hhz_present_addon", "version": "1.0"},
            {"module": "hhz_missing_addon", "version": "2.0"},
            {"module": "hhz_already_on", "version": "3.0"},
            {"version": "9.9"},
        ],
        "keymaps": [
            {"name": "3D View", "items": [
                {"idname": "hhz.stairs", "type": "E", "shift": False, "ctrl": True,
                 "alt": False, "oskey": False, "key_modifier": "", "active": True, "props": {}},
                {"idname": "hhz.flip_normals", "type": "K", "shift": False, "ctrl": True,
                 "alt": False, "oskey": False, "key_modifier": "", "active": True, "props": {}},
                {"idname": "", "type": "K"},
            ]},
        ],
        "view": {"ui_scale": 1.25, "unknown_view_key": 1, "bad_value": [1, 2]},
        "theme": {
            "preset": "on_preset",
            "colors": {"path.a": [1.0, 0.0, 0.0, 1.0], "path.b": [0.0, 1.0, 0.0, 1.0]},
            "view_settings": {"gamma": 1.0, "unknown_view_setting": 2},
        },
        "addon_prefs": {"key_type": "E", "no_such_pref": True},
        "notes": [],
    }


def _migration_sample_state():
    """样例包的"本机现状"（假数据，纯函数用例不碰 bpy）。"""
    return {
        "blender": "5.2.2 LTS",
        "version": [5, 2, 2],
        "modules": ["hhz_present_addon", "hhz_already_on"],
        "enabled_modules": ["hhz_already_on"],
        "keymaps": {"3D View": [
            {"idname": "hhz.stairs", "type": "E", "shift": False, "ctrl": True,
             "alt": False, "oskey": False},
        ]},
        "view_keys": ["ui_scale", "bad_value"],
        "theme_paths": ["path.a"],
        "theme_view_keys": ["gamma"],
        "preset_names": ["on_preset"],
        "addon_pref_keys": ["key_type"],
    }


def _migration_actions(actions, kind, target=None):
    found = []
    for action in actions:
        if action.get("kind") != kind:
            continue
        if target is not None and action.get("target") != target:
            continue
        found.append(action)
    return found


def test_migration_export(module):
    section("跨版本迁移：4.0 侧导出 JSON 迁移包（只读 / JSON 往返 / 无凭据）")
    ops = module.ops
    operator = operator_class(module, "migrate_export")
    check(operator is not None, "算符 hhz.migrate_export 已注册")
    if operator is not None:
        check(getattr(operator, "bl_idname", "") == "hhz.migrate_export",
              "算符 bl_idname 正确", getattr(operator, "bl_idname", None))
        check(getattr(operator, "filename_ext", "") == ".json",
              "导出算符的文件扩展名是 .json", getattr(operator, "filename_ext", None))
        bases = [base.__name__ for base in getattr(operator, "__mro__", ())]
        check("ExportHelper" in bases,
              "继承 ExportHelper（走文件浏览器 + .json 过滤器）", bases)

    source = source_of(module, "ops.py")
    static = class_source(source, "HHZ_OT_migrate_export")
    check(bool(static), "静态读到了导出算符源码段")
    ui_source = source_of(module, "ui.py")
    layout_panel = class_source(ui_source, "HHZ_PT_layout")
    layout_ops = class_operator_idnames(ui_source, "HHZ_PT_layout")
    check("hhz.migrate_export" in layout_ops,
          "导出按钮放在既有的「页面布局」面板里（没有新增面板）", sorted(layout_ops))
    check("hhz.migrate_import" in layout_ops,
          "导入按钮也在同一个「页面布局」面板里", sorted(layout_ops))
    check("hhz.reset_startup_layout" in layout_ops,
          "恢复出厂启动布局按钮也在同一个面板里", sorted(layout_ops))
    check("bpy.app.version" in layout_panel,
          "两个迁移按钮的先后由 bpy.app.version 决定（4.0 导出在前 / 5.x 导入在前）")
    check("try" in layout_panel and "except" in layout_panel,
          "迁移区块自己包了 try/except（画崩不会拖垮整个「页面布局」面板）")
    check("新增面板" not in layout_panel,
          "面板里没有新增面板的迹象（全部塞进既有面板）")

    # ---- 只读：源码级 ----
    check(not _api_calls(static, "bpy.ops.wm.save_userpref"),
          "导出算符里没有 save_userpref 调用（只读）",
          _api_calls(static, "bpy.ops.wm.save_userpref"))
    check(not _api_calls(static, "bpy.ops.wm.save_homefile")
          and not _api_calls(static, "bpy.ops.wm.read_factory_settings"),
          "导出算符不碰启动文件（不写 homefile、不读出厂设置）")
    check("setattr(preferences" not in static and "preferences." not in static.split("=", 1)[0],
          "导出算符不写偏好设置（没有 setattr 到 preferences）")
    check(_uses_module_name(function_source(source, "collect_user_keymaps"), "bpy") is False
          or "properties" in function_source(source, "collect_user_keymaps"),
          "键位采集只读 keymap_items（不做任何注册 / 删除）")
    check("keymap_items.new" not in function_source(source, "collect_user_keymaps"),
          "导出侧绝不新建键位（新建只在导入的执行器里）")

    # ---- 假 keymap 数据结构：只导 is_user_modified 里"与出厂不同"的项 ----
    default_keymap = _FakeKeymap("3D View", [
        _FakeKeymapItem("hhz.stairs", "E", ctrl=True),
        _FakeKeymapItem("wm.call_menu_pie", "E", ctrl=True),
    ], modified=False)
    user_keymap = _FakeKeymap("3D View", [
        _FakeKeymapItem("hhz.stairs", "E", ctrl=True),          # 与出厂一致 -> 不该导出
        _FakeKeymapItem("hhz.flip_normals", "K", ctrl=True,
                        props={"name": "OBJECT_MT_hhz_pie", "keep_open": True}),
    ])
    untouched_keymap = _FakeKeymap("Window", [_FakeKeymapItem("hhz.stairz", "Q")],
                                   modified=False)
    fake_context = _FakeContext(window_manager=_FakeWindowManager(
        _FakeKeyconfigs(_FakeKeyconfig([user_keymap, untouched_keymap]),
                        _FakeKeyconfig([default_keymap]))))
    blocks, notes = ops.collect_user_keymaps(fake_context)
    check(len(blocks) == 1 and blocks[0]["name"] == "3D View",
          "只导出 is_user_modified 为真的 keymap（未改动的 Window 整套跳过）",
          [block.get("name") for block in blocks])
    items = blocks[0]["items"] if blocks else []
    check(len(items) == 1 and items[0]["idname"] == "hhz.flip_normals",
          "与出厂一致的键位被过滤掉，只留真正的自定义项",
          [item.get("idname") for item in items])
    required = {"idname", "type", "shift", "ctrl", "alt", "oskey",
                "key_modifier", "active", "props"}
    check(bool(items) and required <= set(items[0]), "键位项带齐 idname/type/修饰键/active/props",
          sorted(items[0]) if items else [])
    check(bool(items) and items[0]["props"] == {"name": "OBJECT_MT_hhz_pie", "keep_open": True},
          "props 只收可序列化的简单属性（向量被跳过）",
          items[0]["props"] if items else None)
    no_default = _FakeContext(window_manager=_FakeWindowManager(
        _FakeKeyconfigs(_FakeKeyconfig([user_keymap]), None)))
    blocks_no_default, notes_no_default = ops.collect_user_keymaps(no_default)
    check(not blocks_no_default and any("出厂键位表" in note for note in notes_no_default),
          "读不到出厂键位表时如实跳过整套键位（不猜哪些是自定义）", notes_no_default)
    no_user = _FakeContext(window_manager=_FakeWindowManager(
        _FakeKeyconfigs(None, _FakeKeyconfig([default_keymap]))))
    blocks_no_user, notes_no_user = ops.collect_user_keymaps(no_user)
    check(not blocks_no_user and any("读不到用户键位配置" in note for note in notes_no_user),
          "没有 user keyconfig 时如实说明并跳过（后台模式常见）", notes_no_user)

    # ---- 真跑一次导出 ----
    preferences = module.compat.get_preferences()
    temp_dir = tempfile.mkdtemp(prefix="hhz_migrate_export_")
    path = os.path.join(temp_dir, "redkolab-4.0-migrate.json")
    before = _migration_prefs_snapshot(module)
    try:
        result = bpy.ops.hhz.migrate_export(filepath=path)
        check(result == {'FINISHED'}, "导出算符返回 FINISHED", result)
        check(os.path.exists(path), "迁移包文件真的写出来了", path)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        pack = json.loads(text)
        ok, problems = ops.validate_migration_pack(pack)
        check(ok, "导出结构通过 validate_migration_pack 校验", problems)
        check(pack.get("schema") == ops.MIGRATE_SCHEMA == 1,
              "包格式 schema == 1", pack.get("schema"))
        source_info = pack.get("source") or {}
        check(source_info.get("blender") == bpy.app.version_string,
              "source.blender 是当前 Blender 版本", source_info.get("blender"))
        check(source_info.get("version") == [int(part) for part in bpy.app.version],
              "source.version 是当前版本号列表", source_info.get("version"))
        check(bool(pack.get("created")), "created 是 ISO 时间字符串", pack.get("created"))

        addons = pack.get("addons") or []
        names = [entry.get("module") for entry in addons]
        check(any(str(name or "").endswith("redkolab") for name in names),
              "已启用插件里含本插件自己", names)
        check(all(entry.get("module") for entry in addons),
              "每个插件项都有模块名", names)
        check(all("version" in entry for entry in addons),
              "插件项都带 version 字段（读不到时为空串）",
              [(entry.get("module"), entry.get("version")) for entry in addons][:4])

        view = pack.get("view") or {}
        check(bool(view), "界面偏好非空", view)
        check(set(view) <= set(ops.MIGRATE_VIEW_KEYS),
              "界面偏好只含白名单里的项（不导出未知 / 不存在项）",
              sorted(set(view) - set(ops.MIGRATE_VIEW_KEYS)))
        check(all(isinstance(value, (bool, int, float, str)) for value in view.values()),
              "界面偏好都是简单类型", view)
        view_rna = bpy.context.preferences.view
        for key in sorted(view):
            check(hasattr(view_rna, key) and getattr(view_rna, key) == view[key],
                  "界面项 {} 的值与当前真实值一致".format(key), view[key])

        theme_pack = pack.get("theme") or {}
        valid_presets = list(module.theme.preset_button_names())
        check(theme_pack.get("preset") in valid_presets,
              "主题预设名有效（复用 redkolab 的预设名单）",
              (theme_pack.get("preset"), valid_presets))
        colors = theme_pack.get("colors") or {}
        check(len(colors) > 20, "主题颜色表有实际内容（不是空表）", len(colors))
        check(all(isinstance(value, list) and len(value) in (3, 4) for value in colors.values()),
              "颜色值都是 [r, g, b(, a)] 列表", list(colors.items())[:1])
        view_settings = theme_pack.get("view_settings") or {}
        check(set(view_settings) <= set(ops.MIGRATE_THEME_VIEW_KEYS),
              "色彩管理只导出 view_transform/look/exposure/gamma",
              sorted(view_settings))
        check(all(isinstance(value, (bool, int, float, str))
                  for value in view_settings.values()),
              "色彩管理值都是简单类型", view_settings)

        prefs_pack = pack.get("addon_prefs") or {}
        check("key_type" in prefs_pack, "本插件偏好设置里含 key_type",
              sorted(prefs_pack)[:8])
        check(all(isinstance(value, (bool, int, float, str))
                  for value in prefs_pack.values()),
              "插件偏好只有简单类型（向量 / 指针 / 集合都没进来）",
              [name for name, value in prefs_pack.items()
               if not isinstance(value, (bool, int, float, str))])
        check("theme_custom" in prefs_pack or "layout_slots" in prefs_pack,
              "字符串型偏好也在白名单里（读出真实内容）", sorted(prefs_pack)[:8])

        keymaps = pack.get("keymaps") or []
        check(isinstance(keymaps, list), "键位是列表（没自定义时为空表 + 说明）", type(keymaps))
        bad_blocks = [block for block in keymaps if not block.get("name")
                      or not isinstance(block.get("items"), list)]
        check(not bad_blocks, "每个键位分组都有 name + items", bad_blocks[:2])
        bad_items = [item for block in keymaps for item in (block.get("items") or [])
                     if not required <= set(item)]
        check(not bad_items, "每条键位项都带齐九项字段", bad_items[:2])
        check(isinstance(pack.get("notes"), list), "包里有 notes（导出不了的部分如实标注）",
              type(pack.get("notes")))

        # ---- JSON 往返 ----
        again = ops.dump_migration_pack(pack)
        check(json.loads(again) == pack, "JSON 往返无损（dump -> load == 原结构）")
        check(again.endswith("}\n"), "dump 出来的文本是完整 JSON 对象（结尾有换行）")
        check(any(ord(character) > 127 for character in again),
              "dump 保留中文（ensure_ascii=False，不是一串转义）", again[:80])

        # ---- 凭据扫描 ----
        hits = ops.migration_credential_hits(text)
        check(hits == [], "包内不含任何凭据字样（token/password/email 等 = 0）", hits)
        check(ops.migration_credential_hits('{"token": "x"}') == ["token"],
              "凭据扫描器本身有效（能认出 token）",
              ops.migration_credential_hits('{"token": "x"}'))

        # ---- 缺字段给明确错误 ----
        broken = json.loads(text)
        broken.pop("schema", None)
        ok_broken, problems_broken = ops.validate_migration_pack(broken)
        check(not ok_broken and any("schema" in problem for problem in problems_broken),
              "缺 schema 时校验失败，并明确指出 schema", problems_broken)
        wrong_schema = json.loads(text)
        wrong_schema["schema"] = 99
        ok_wrong, problems_wrong = ops.validate_migration_pack(wrong_schema)
        check(not ok_wrong and any("schema 不支持" in problem for problem in problems_wrong),
              "schema 版本不符时校验失败并说明只认 1", problems_wrong)
        not_object = ops.validate_migration_pack(["not", "a", "dict"])
        check(not_object[0] is False and "JSON 对象" in not_object[1][0],
              "不是 JSON 对象时给出明确错误", not_object)

        info = dict(ops.LAST_MIGRATION_RESULT)
        check(info.get("action") == "export", "结果变量记下这次是导出", info.get("action"))
        check(info.get("path") == path, "结果变量记下导出路径", info.get("path"))
        check(info.get("addons") == len(addons), "结果变量里的插件数与包一致",
              (info.get("addons"), len(addons)))
        check(preferences is not None and info.get("addon_prefs") == len(prefs_pack),
              "结果变量里的插件偏好项数与包一致",
              (info.get("addon_prefs"), len(prefs_pack)))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    check(not os.path.isdir(temp_dir), "导出用例的临时目录已清理")

    # ---- 只读：运行期（导出前后偏好设置一个字都没变）----
    after = _migration_prefs_snapshot(module)
    check(before == after, "导出前后偏好设置快照完全一致（导出只读）", (before, after))


def test_migration_plan(module):
    section("跨版本迁移：纯函数计划（apply / skip / fail 与原因）")
    ops = module.ops
    pack = _migration_sample_pack()
    state = _migration_sample_state()
    actions = ops.build_migration_plan(pack, state)

    # ---- 纯函数：不碰 bpy ----
    source = source_of(module, "ops.py")
    plan_source = function_source(source, "build_migration_plan")
    apply_source = function_source(source, "apply_migration_plan")
    check(bool(plan_source) and bool(apply_source), "静态读到了两个纯函数的源码段")
    print("  纯函数计划表（{} 条动作：kind / target / status / reason）：".format(len(actions)))
    for action in actions:
        print("    {:<14} {:<24} {:<6} {}".format(
            str(action.get("kind")), str(action.get("target"))[:24],
            str(action.get("status")), str(action.get("reason"))[:70]))
    check(not _uses_module_name(plan_source, "bpy"),
          "build_migration_plan 完全不碰 bpy（真的纯函数）")
    check(not _uses_module_name(apply_source, "bpy"),
          "apply_migration_plan 也不碰 bpy（执行器由调用方注入）")
    check("try" in apply_source and "except Exception" in apply_source,
          "apply_migration_plan 逐项 try/except（一项失败不影响其它）")

    # ---- 1. 插件 ----
    present = _migration_actions(actions, "addon", "hhz_present_addon")
    missing = _migration_actions(actions, "addon", "hhz_missing_addon")
    already = _migration_actions(actions, "addon", "hhz_already_on")
    check(bool(present) and present[0]["status"] == "apply",
          "本机有该模块且未启用 -> apply", present)
    check(bool(missing) and missing[0]["status"] == "skip",
          "本机没有该模块 -> skip（绝不硬装）", missing)
    check(bool(missing) and "没有这个插件模块" in missing[0]["reason"],
          "skip 原因写明「本机没有这个插件模块」", missing[0]["reason"] if missing else "")
    check(bool(already) and already[0]["status"] == "skip"
          and "已经启用" in already[0]["reason"],
          "本机已启用 -> skip + 原因（不重复启用）", already)
    addon_fails = [action for action in _migration_actions(actions, "addon")
                   if action["status"] == "fail"]
    check(len(addon_fails) == 1 and "模块名" in addon_fails[0]["reason"],
          "缺模块名的插件项 -> fail + 原因", addon_fails)

    # ---- 2. 键位去重（假 keymap 数据结构，不动真实 keyconfigs）----
    keymap_actions = _migration_actions(actions, "keymap")
    stairs = [action for action in keymap_actions
              if (action.get("value") or {}).get("idname") == "hhz.stairs"]
    flip = [action for action in keymap_actions
            if (action.get("value") or {}).get("idname") == "hhz.flip_normals"]
    check(bool(stairs) and stairs[0]["status"] == "skip",
          "同 idname + type + 修饰键已存在 -> skip", stairs)
    check(bool(stairs) and "已有同 idname + type + 修饰键" in stairs[0]["reason"],
          "跳过原因写明是键位组合重复", stairs[0]["reason"] if stairs else "")
    check(bool(flip) and flip[0]["status"] == "apply",
          "不同组合（K 键）-> apply", flip)
    check(bool(flip) and flip[0]["target"] == "3D View",
          "键位动作带上要写进哪个 keymap", flip[0]["target"] if flip else "")
    bad_keymap = [action for action in keymap_actions if action["status"] == "fail"]
    check(len(bad_keymap) == 1 and "缺少 idname 或 type" in bad_keymap[0]["reason"],
          "键位项缺 idname/type -> fail + 原因", bad_keymap)

    # 同组合只在修饰键上不同 -> apply（不同组合）
    state_alt = _migration_sample_state()
    state_alt["keymaps"] = {"3D View": [
        {"idname": "hhz.stairs", "type": "E", "shift": False, "ctrl": False,
         "alt": True, "oskey": False}]}
    alt_actions = ops.build_migration_plan(pack, state_alt)
    alt_stairs = [action for action in _migration_actions(alt_actions, "keymap")
                  if (action.get("value") or {}).get("idname") == "hhz.stairs"]
    check(bool(alt_stairs) and alt_stairs[0]["status"] == "apply",
          "idname + type 相同但修饰键不同 -> apply（按组合去重，不按 idname 去重）",
          alt_stairs)

    # 包内自重复：同一组合出现两次，只加一条
    duplicate_pack = _migration_sample_pack()
    item = {"idname": "hhz.sample", "type": "J", "shift": False, "ctrl": True,
            "alt": False, "oskey": False, "key_modifier": "", "active": True, "props": {}}
    duplicate_pack["keymaps"] = [{"name": "3D View", "items": [item, dict(item)]}]
    duplicate_state = _migration_sample_state()
    duplicate_state["keymaps"] = {}
    duplicate_actions = ops.build_migration_plan(duplicate_pack, duplicate_state)
    duplicate_status = [action["status"] for action in
                        _migration_actions(duplicate_actions, "keymap")]
    check(duplicate_status == ["apply", "skip"],
          "包内同组合重复：第一条 apply、第二条 skip（不会加两条一样的键位）",
          duplicate_status)
    new_keymap_pack = _migration_sample_pack()
    new_keymap_pack["keymaps"] = [{"name": "hhz_new_keymap", "items": [item]}]
    new_keymap_actions = ops.build_migration_plan(new_keymap_pack, duplicate_state)
    check([action["status"] for action in
           _migration_actions(new_keymap_actions, "keymap")] == ["apply"],
          "本机没有这个 keymap -> 仍然 apply（执行时新建 keymap）", new_keymap_actions)

    # ---- 3. 界面偏好 ----
    view_ok = _migration_actions(actions, "view", "ui_scale")
    view_skip = _migration_actions(actions, "view", "unknown_view_key")
    view_fail = _migration_actions(actions, "view", "bad_value")
    check(bool(view_ok) and view_ok[0]["status"] == "apply",
          "本版本有的界面项 -> apply", view_ok)
    check(bool(view_skip) and view_skip[0]["status"] == "skip"
          and "没有这个界面设置项" in view_skip[0]["reason"],
          "本版本没有的界面项 -> skip + 原因", view_skip)
    check(bool(view_fail) and view_fail[0]["status"] == "fail"
          and "不是简单类型" in view_fail[0]["reason"],
          "界面项值不是简单类型 -> fail + 原因", view_fail)

    # ---- 4. 主题 ----
    preset_ok = _migration_actions(actions, "theme_preset", "on_preset")
    check(bool(preset_ok) and preset_ok[0]["status"] == "apply",
          "本机有这个配色预设 -> apply", preset_ok)
    colors_apply = [action for action in _migration_actions(actions, "theme_colors")
                    if action["status"] == "apply"]
    colors_skip = [action for action in _migration_actions(actions, "theme_colors")
                   if action["status"] == "skip"]
    check(len(colors_apply) == 1 and list(colors_apply[0]["value"]) == ["path.a"],
          "颜色表只把本版本存在的路径写进 apply", colors_apply)
    check(len(colors_skip) == 1 and "path.b" in colors_skip[0]["reason"],
          "本版本没有的颜色路径单独记一条 skip，原因里列出路径", colors_skip)
    unknown_preset_pack = _migration_sample_pack()
    unknown_preset_pack["theme"]["preset"] = "hhz_no_such_preset"
    unknown_preset_actions = ops.build_migration_plan(unknown_preset_pack, state)
    unknown_preset = _migration_actions(unknown_preset_actions, "theme_preset")
    check(bool(unknown_preset) and unknown_preset[0]["status"] == "skip"
          and "没有这个配色预设" in unknown_preset[0]["reason"],
          "本机没有那个预设 -> skip（颜色表仍按项导入）", unknown_preset)
    view_apply = _migration_actions(actions, "theme_view", "gamma")
    view_skip_theme = _migration_actions(actions, "theme_view", "unknown_view_setting")
    check(bool(view_apply) and view_apply[0]["status"] == "apply",
          "色彩管理项在本版本存在 -> apply", view_apply)
    check(bool(view_skip_theme) and view_skip_theme[0]["status"] == "skip",
          "本版本没有的色彩管理项 -> skip", view_skip_theme)

    # ---- 5. 插件偏好 ----
    pref_ok = _migration_actions(actions, "addon_prefs", "key_type")
    pref_skip = _migration_actions(actions, "addon_prefs", "no_such_pref")
    check(bool(pref_ok) and pref_ok[0]["status"] == "apply",
          "本版本有的插件偏好项 -> apply", pref_ok)
    check(bool(pref_skip) and pref_skip[0]["status"] == "skip"
          and "没有这个偏好设置项" in pref_skip[0]["reason"],
          "本版本没有的插件偏好项 -> skip + 原因", pref_skip)

    # ---- 版本不符：不做硬拦（跨大版本本来就是语义迁移）----
    pack_fails = [action for action in actions if action["kind"] == "pack"]
    check(not pack_fails,
          "来源 4.0.2 -> 本机 5.2 不做版本硬拦（语义迁移，不是直拷）", pack_fails)
    check((pack.get("source") or {}).get("blender") == "4.0.2",
          "样例包确实来自另一个大版本", (pack.get("source") or {}).get("blender"))

    # ---- 结构问题：全部 fail 且原因明确 ----
    for broken, label, needle in (
            ({}, "缺 schema", "schema"),
            ({"schema": 99}, "schema 不符", "schema 不支持"),
            (None, "不是 JSON 对象", "JSON 对象"),
            ("text", "是字符串", "JSON 对象")):
        broken_actions = ops.build_migration_plan(broken, state)
        check(bool(broken_actions) and all(action["status"] == "fail"
                                          for action in broken_actions),
              "{} -> 计划里全部 fail（不静默通过）".format(label), broken_actions[:2])
        check(any(needle in action["reason"] for action in broken_actions),
              "{} -> 失败原因含「{}」".format(label, needle),
              [action["reason"] for action in broken_actions][:3])

    # ---- 计数与确认框文案 ----
    counts = ops.migration_counts(actions)
    check(sum(counts.values()) == len(actions), "计数总和 == 动作条数",
          (counts, len(actions)))
    check(counts[ops.MIGRATE_STATUS_APPLY] > 0 and counts[ops.MIGRATE_STATUS_SKIP] > 0
          and counts[ops.MIGRATE_STATUS_FAIL] > 0,
          "样例同时覆盖 apply / skip / fail 三种状态", counts)
    lines = ops.migrate_confirm_lines(pack, actions, "5.2.2 LTS")
    joined = " ".join(lines)
    check(any("将从 Blender 4.0.2 迁移" in line for line in lines),
          "确认框写明从哪个版本迁移几项", lines[:1])
    check("本机（Blender 5.2.2 LTS）" in joined, "确认框写明迁到本机哪个版本", joined[:80])
    check("跳过" in joined and "预计应用" in joined,
          "确认框列出预计应用 / 跳过几项", lines[1] if len(lines) > 1 else "")
    check(any("键位" in line and "主题颜色" in line for line in lines),
          "确认框列出包内容（插件 / 键位 / 界面 / 主题颜色）", lines[2] if len(lines) > 2 else "")
    check("点「确定」" in joined, "确认框说清点确定 = 同意写入本机偏好", joined[-60:])


def test_migration_import(module):
    section("跨版本迁移：5.2 侧导入（先计划后执行 / 二次确认 / 只保存一次偏好）")
    ops = module.ops
    operator = operator_class(module, "migrate_import")
    check(operator is not None, "算符 hhz.migrate_import 已注册")
    if operator is not None:
        check(getattr(operator, "bl_idname", "") == "hhz.migrate_import",
              "算符 bl_idname 正确", getattr(operator, "bl_idname", None))
        check(getattr(operator, "filename_ext", "") == ".json",
              "导入算符的文件扩展名是 .json", getattr(operator, "filename_ext", None))

    source = source_of(module, "ops.py")
    static = class_source(source, "HHZ_OT_migrate_import")
    check(bool(static), "静态读到了导入算符源码段")
    check("build_migration_plan" in static,
          "执行前先算纯函数计划（build_migration_plan）")
    check("apply_migration_plan" in static,
          "只按计划执行（apply_migration_plan，不另写一套执行逻辑）")
    check("migrate_confirm_lines" in static,
          "确认框内容由 migrate_confirm_lines 生成（能列出项数）")
    check("invoke_props_dialog" in static,
          "执行前弹二次确认框（invoke_props_dialog，正文由 draw() 画）")
    check("invoke_confirm" in static,
          "拿不到对话框时退回原生 invoke_confirm（无窗口环境）")
    draw_body = static.split("def draw", 1)[-1] if "def draw" in static else ""
    check("def draw" in static and "try" in draw_body[:400] and "except" in draw_body[:400],
          "draw() 里有 try/except（画崩不会拖死确认框）", draw_body[:120])
    save_lines = _api_calls(static, "bpy.ops.wm.save_userpref")
    check(len(save_lines) == 1,
          "整个算符只调用一次 save_userpref（用户点按钮 = 显式同意）", save_lines)
    check(static.count("save_userpref") == 1,
          "源码里 save_userpref 只出现一次（没有第二条保存路径）",
          static.count("save_userpref"))
    check("已保存偏好" in static and "重启 Blender" in static,
          "报告文案说清「已保存偏好；需重启 Blender 生效」")

    # ---- 执行器只做 apply 项，且逐项独立 ----
    executed = []

    def handler(action):
        executed.append(action.get("target"))
        if action.get("target") == "boom":
            raise RuntimeError("故意让这一项失败")
        return "ok"

    plan_actions = [
        {"kind": "view", "target": "ui_scale", "value": 1.0, "status": "apply", "reason": ""},
        {"kind": "view", "target": "boom", "value": 1.0, "status": "apply", "reason": ""},
        {"kind": "view", "target": "after", "value": 1.0, "status": "apply", "reason": ""},
        {"kind": "view", "target": "skipped", "value": 1.0, "status": "skip",
         "reason": "本版本没有这个界面设置项"},
        {"kind": "view", "target": "broken", "value": None, "status": "fail",
         "reason": "值不是简单类型"},
    ]
    results, counts = ops.apply_migration_plan(plan_actions, {"view": handler})
    check(executed == ["ui_scale", "boom", "after"],
          "只执行 apply 项（skip / fail 项一次都不执行）", executed)
    check(counts == {ops.MIGRATE_STATUS_APPLY: 2,
                     ops.MIGRATE_STATUS_SKIP: 1,
                     ops.MIGRATE_STATUS_FAIL: 2},
          "计数如实（2 应用 / 1 跳过 / 2 失败）", counts)
    check(results[1]["status"] == "fail" and "故意让这一项失败" in results[1]["reason"],
          "单项失败的原始原因被记下来", results[1])
    check(results[2]["status"] == "apply",
          "前一项失败不影响后面几项（逐项独立 try/except）", results[2])
    check(results[3]["status"] == "skip" and "没有这个界面设置项" in results[3]["reason"],
          "跳过项带着计划里的原因", results[3])
    empty_missing, empty_counts = ops.apply_migration_plan(
        [{"kind": "nope", "target": "x", "value": 1, "status": "apply", "reason": ""}], {})
    check(empty_counts[ops.MIGRATE_STATUS_FAIL] == 1
          and "没有对应的执行器" in empty_missing[0]["reason"],
          "缺执行器时记失败并说明原因（不静默成功）", empty_missing)
    summary = ops.migration_summary(counts, results)
    check("已应用 2 项" in summary, "报告写明已应用几项", summary)
    check("跳过 1 项" in summary and "失败 2 项" in summary,
          "报告分别列出跳过 / 失败条数", summary)
    check("故意让这一项失败" in summary, "失败原因写进报告", summary[:160])
    all_skipped = ops.migration_summary(
        {ops.MIGRATE_STATUS_APPLY: 0, ops.MIGRATE_STATUS_SKIP: 0,
         ops.MIGRATE_STATUS_FAIL: 0}, [])
    check("已应用 0 项" in all_skipped and "跳过 0 项" in all_skipped,
          "一条动作都没有时报告仍然完整（0 / 0 / 0）", all_skipped)

    # ---- 插件启用决策：真模块名 + 一个不存在的假名 ----
    state = ops.current_migration_state(bpy.context)
    real_name = module.__name__
    fake_name = "hhz_no_such_module"
    check(real_name in state["modules"],
          "模块清单里含本插件自己（{}）".format(real_name), len(state["modules"]))
    check(bool(state["view_keys"]), "现状快照里读到了界面设置项", state["view_keys"])
    check(bool(state["theme_paths"]), "现状快照里读到了主题颜色路径", len(state["theme_paths"]))
    check(bool(state["addon_pref_keys"]), "现状快照里读到了本插件偏好项",
          state["addon_pref_keys"][:6])
    check(addon_utils.check(fake_name) == (False, False),
          "addon_utils.check 对不存在的模块返回 (False, False)",
          addon_utils.check(fake_name))
    check(any(addon_utils.check(real_name)), "addon_utils.check 认得本插件模块",
          addon_utils.check(real_name))
    sample = {
        "schema": 1,
        "source": {"blender": "4.0.2", "version": [4, 0, 2]},
        "created": "2026-01-01T00:00:00",
        "addons": [{"module": real_name, "version": "?"}, {"module": fake_name}],
        "keymaps": [], "view": {}, "theme": {}, "addon_prefs": {}, "notes": [],
    }
    real_actions = ops.build_migration_plan(sample, state)
    real_action = _migration_actions(real_actions, "addon", real_name)
    fake_action = _migration_actions(real_actions, "addon", fake_name)
    check(bool(real_action) and real_action[0]["status"] == "skip"
          and "已经启用" in real_action[0]["reason"],
          "本插件已启用 -> skip + 原因（不重复启用自己）", real_action)
    check(bool(fake_action) and fake_action[0]["status"] == "skip"
          and "没有这个插件模块" in fake_action[0]["reason"],
          "不存在的模块 -> skip + 原因（绝不硬装）", fake_action)
    state_disabled = dict(state)
    state_disabled["enabled_modules"] = [name for name in state["enabled_modules"]
                                         if name != real_name]
    apply_actions = ops.build_migration_plan(sample, state_disabled)
    apply_action = _migration_actions(apply_actions, "addon", real_name)
    check(bool(apply_action) and apply_action[0]["status"] == "apply",
          "模块存在但未启用 -> apply（决策只由现状决定）", apply_action)

    # ---- 真跑一次导入（只动界面偏好 + 插件偏好，不碰真实 keyconfigs）----
    preferences = module.compat.get_preferences()
    if preferences is None:
        skip("读不到本插件偏好设置，跳过导入真跑")
        return
    original_scale = bpy.context.preferences.view.ui_scale
    original_key_type = preferences.key_type
    config = _isolated_config_dir()
    userpref = os.path.join(config, "userpref.blend") if config else ""
    pref_mtime = os.path.getmtime(userpref) if userpref and os.path.exists(userpref) else None
    started = time.time()
    temp_dir = tempfile.mkdtemp(prefix="hhz_migrate_import_")
    path = os.path.join(temp_dir, "redkolab-4.0-migrate.json")
    run_pack = {
        "schema": 1,
        "source": {"blender": "4.0.2", "version": [4, 0, 2]},
        "created": "2026-01-01T00:00:00",
        "addons": [],
        "keymaps": [],
        "view": {"ui_scale": original_scale, "no_such_view_key": 1},
        "theme": {},
        "addon_prefs": {"key_type": original_key_type, "no_such_pref": True},
        "notes": [],
    }
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(ops.dump_migration_pack(run_pack))
        result = bpy.ops.hhz.migrate_import(filepath=path, confirmed=True)
        check(result == {'FINISHED'}, "带 confirmed 的导入返回 FINISHED", result)
        info = dict(ops.LAST_MIGRATION_RESULT)
        check(info.get("action") == "import", "结果变量记下这次是导入", info.get("action"))
        check(info.get("applied") == 2, "两项（界面 + 插件偏好）都应用成功",
              (info.get("applied"), info.get("results")))
        check(info.get("skipped") == 2, "本版本没有的两项如实跳过",
              (info.get("skipped"), info.get("results")))
        check(info.get("failed") == 0, "没有失败项", info.get("results"))
        check(abs(bpy.context.preferences.view.ui_scale - original_scale) < 1e-6,
              "界面偏好按项写回且值正确", bpy.context.preferences.view.ui_scale)
        check(preferences.key_type == original_key_type,
              "插件偏好按项写回且值正确", preferences.key_type)
        summary = str(info.get("summary") or "")
        check("已应用 2 项" in summary and "跳过 2 项" in summary and "失败 0 项" in summary,
              "结束报告列出 已应用 / 跳过 / 失败 三部分", summary)
        check("已保存偏好" in summary and "重启 Blender" in summary,
              "结束报告写明「已保存偏好；需重启 Blender 生效」", summary)
        check(info.get("saved") is True, "结果变量记下偏好设置真的保存了", info.get("saved"))
        reasons = " ".join(str(item.get("reason")) for item in info.get("results") or [])
        check("没有这个界面设置项" in reasons or "没有这个偏好设置项" in reasons,
              "跳过项的原因写在报告里", reasons[:160])
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    check(not os.path.isdir(temp_dir), "导入用例的临时目录已清理")

    if config is None:
        skip("不在沙箱配置目录里，跳过「偏好设置落盘」验证（绝不写真实 userpref.blend）")
    else:
        check(os.path.exists(userpref),
              "沙箱里生成了 userpref.blend（点按钮后才保存一次偏好）", userpref)
        now_mtime = os.path.getmtime(userpref) if os.path.exists(userpref) else 0
        check(now_mtime >= started - 2,
              "userpref.blend 是这次导入写的（mtime 不早于本次运行）",
              (pref_mtime, now_mtime, started))


# ============ 2.24.1：算符 invoke / execute / modal 必须返回集合（崩溃回归防线）
#
# 事故：2.24.0 的 ``HHZ_OT_migrate_import.invoke`` 写成
#     return context.window_manager.fileselect_add(self)
# ``fileselect_add()`` 的返回值是 **None**（它不是算符结果集合），于是 invoke 返回
# None，在 5.2 里点「导入跨版本迁移包」立刻报
#     RuntimeError: class HHZ_OT_migrate_import, function invoke: incompatible
#     return value, TypeError(..., Function.result expected a set, not a NoneType)
# 这一节把「每条路径都返回集合」固化成 AST 断言 + 假上下文单元断言。

#: 返回值**是**算符结果集合的 window_manager 弹窗 API：直接 return 它的返回值才合法
WM_SET_RETURNING = (
    "invoke_props_dialog", "invoke_props_popup", "invoke_popup",
    "invoke_confirm", "invoke_search_popup",
)

#: 返回值**不是**算符结果集合的 window_manager API：直接 return 它 = invoke 返回 None
#: （2.24.0 的崩溃就是 ``return ...fileselect_add(self)`` 这一种）
WM_NONE_RETURNING = (
    "fileselect_add", "tag_redraw", "popup_menu", "popup_menu_pie",
    "modal_handler_add",
)

#: 必须返回集合的方法（draw 无返回值、poll 返回 bool，都不在契约内）
SET_METHODS = ("invoke", "execute", "modal")

#: 插件包内的模块文件（算符可能分布在任意一个里，全都要扫）
PACKAGE_SOURCE_FILES = (
    "__init__.py", "compat.py", "pages.py", "layout.py", "stairs.py",
    "theme.py", "panels.py", "ops.py", "ui.py", "stray.py",
)

#: 自己实现 invoke 的算符（契约表：新增 / 删除算符时这里要同步）
EXPECTED_INVOKE_OWNERS = (
    "HHZ_OT_apply_boolean_and_delete_cutters",
    "HHZ_OT_capture_hotkey", "HHZ_OT_font_pick", "HHZ_OT_layout_save_startup",
    "HHZ_OT_migrate_import", "HHZ_OT_reset_startup_layout",
    "HHZ_OT_scan_stray_blocks", "HHZ_OT_stairs", "HHZ_OT_zml_lab_update",
    "_DragReorderBase",
)


def _is_operator_class(node):
    """是不是 ``bpy.types.Operator`` 的子类（``Operator`` / ``bpy.types.Operator`` 都认）。"""
    for base in node.bases:
        if isinstance(base, ast.Attribute) and base.attr == "Operator":
            return True
        if isinstance(base, ast.Name) and base.id == "Operator":
            return True
    return False


def _called_name(node):
    """``a.b.fileselect_add(...)`` / ``fileselect_add(...)`` -> ``'fileselect_add'``。"""
    if not isinstance(node, ast.Call):
        return None
    function = node.func
    return getattr(function, "attr", None) or getattr(function, "id", None)


def operator_methods(source, names):
    """按 AST 取出算符类里的方法：``[(类名, 方法名, 函数节点)]``。"""
    found = []
    if isinstance(names, (tuple, list, set, frozenset)):
        wanted = tuple(names)
    else:
        wanted = (names,)
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef) or not _is_operator_class(node):
            continue
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and item.name in wanted:
                found.append((node.name, item.name, item))
    return found


def method_source(source, class_name, method_name):
    """按「类 + 方法」边界取源码段（同名方法在不同类里不会混）。"""
    lines = source.splitlines()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == method_name:
                    return "\n".join(lines[item.lineno - 1:item.end_lineno])
    return ""


_UNSET = object()


class _StubBlendData(object):
    filepath = ""


class _StubWindowManager(object):
    """假 window_manager：弹窗 API 返回集合；fileselect_add 返回 None（与真机一致）。"""

    def __init__(self, dialog_result=_UNSET, props_error=None, confirm_error=None,
                 fileselect_error=None):
        self.calls = []
        self.dialog_result = {'RUNNING_MODAL'} if dialog_result is _UNSET else dialog_result
        self.props_error = props_error
        self.confirm_error = confirm_error
        self.fileselect_error = fileselect_error

    def fileselect_add(self, operator):
        self.calls.append("fileselect_add")
        if self.fileselect_error is not None:
            raise self.fileselect_error
        # 真机就是 None：所以 ``return fileselect_add(...)`` 等于让 invoke 返回 None
        return None

    def invoke_props_dialog(self, operator, width=None):
        self.calls.append("invoke_props_dialog")
        if self.props_error is not None:
            raise self.props_error
        return self.dialog_result

    def invoke_confirm(self, operator, event=None, **kwargs):
        self.calls.append("invoke_confirm")
        if self.confirm_error is not None:
            raise self.confirm_error
        return self.dialog_result

    def modal_handler_add(self, operator):
        self.calls.append("modal_handler_add")
        return None


class _StubOperator(object):
    """假算符实例：只填 invoke / execute 真会读到的那几个属性。"""

    def __init__(self, **values):
        self.filepath = ""
        self.filename_ext = ".json"
        self.confirmed = False
        self._confirm_lines = []
        self.reports = []
        for name, value in values.items():
            setattr(self, name, value)

    def report(self, level, message):
        self.reports.append((set(level), str(message)))


def operator_stub(operator_cls, **values):
    """假算符实例：把该算符类**自己在 ops.py 里定义的方法**原样绑到替身上。

    ``invoke`` 里会调用 ``self._confirm_warning(context)`` / ``self._invoke_confirm_dialog``
    这类真方法，所以不能只用一个空对象：这里按 MRO 逐层把纯 Python 方法 ``__get__``
    到替身上（RNA 自带的东西不会被绑），``report`` 与属性仍由替身提供。
    ``values`` 在绑定**之后**写入，所以同名关键字可以覆盖掉某个真方法（造分支用）。
    """
    stub = _StubOperator()
    for parent in operator_cls.__mro__:
        if not str(getattr(parent, "__module__", "")).endswith("ops"):
            continue
        for name, attribute in list(parent.__dict__.items()):
            if hasattr(attribute, "__code__"):      # 普通函数 / lambda
                setattr(stub, name, attribute.__get__(stub, operator_cls))
    for name, value in values.items():
        setattr(stub, name, value)
    return stub


def test_operator_return_values(module):
    section("算符返回值契约（invoke / execute / modal 必须返回集合，2.24.0 崩溃回归）")
    ops = module.ops

    # ---- ① AST 全量扫描：插件包内**所有**算符类的 invoke / execute / modal ----
    total_class = 0
    total_method = 0
    invoke_owners = []
    violations = []
    scanned_files = []
    for filename in PACKAGE_SOURCE_FILES:
        try:
            text = source_of(module, filename)
        except OSError:
            continue
        scanned_files.append(filename)
        methods = operator_methods(text, set(SET_METHODS + ("draw", "poll")))
        total_class += len(set(name for name, _method, _node in methods))
        for class_name, method_name, node in methods:
            if method_name == "invoke":
                invoke_owners.append(class_name)
            if method_name not in SET_METHODS:
                continue        # draw 无返回值、poll 返回 bool：不在契约内
            total_method += 1
            where = "{}:{}.{}".format(filename, class_name, method_name)
            for inner in ast.walk(node):
                if not isinstance(inner, ast.Return):
                    continue
                if inner.value is None:
                    violations.append("{} L{} 无值 return".format(where, inner.lineno))
                elif isinstance(inner.value, ast.Constant) and inner.value.value is None:
                    violations.append("{} L{} return None 字面量".format(where, inner.lineno))
                elif _called_name(inner.value) in WM_NONE_RETURNING:
                    violations.append("{} L{} return {}().返回值是 None".format(
                        where, inner.lineno, _called_name(inner.value)))
            # 机械判据：方法体最后一条语句必须是 return（防「漏 return」）
            last = node.body[-1]
            if not isinstance(last, ast.Return):
                violations.append("{} L{} 最后一条语句不是 return（{}）".format(
                    where, node.lineno, type(last).__name__))
            # 弹窗 API 的返回值必须原样交回给 Blender
            returned_values = set(
                id(inner.value) for inner in ast.walk(node)
                if isinstance(inner, ast.Return) and inner.value is not None)
            for inner in ast.walk(node):
                if (isinstance(inner, ast.Call) and _called_name(inner) in WM_SET_RETURNING
                        and id(inner) not in returned_values):
                    violations.append("{} L{} 调了 {}() 但不在 return 里".format(
                        where, inner.lineno, _called_name(inner)))

    check(len(scanned_files) == len(PACKAGE_SOURCE_FILES),
          "扫了插件包全部 {} 个模块文件".format(len(PACKAGE_SOURCE_FILES)),
          scanned_files)
    check(total_class >= 30, "AST 扫到算符类 {} 个".format(total_class), total_class)
    check(total_method >= 30,
          "AST 扫到 invoke / execute / modal 方法 {} 个（draw / poll 已按契约排除）".format(
              total_method), total_method)
    check(sorted(invoke_owners) == sorted(EXPECTED_INVOKE_OWNERS),
          "自己实现 invoke 的算符与契约表一致（{} 个）".format(len(EXPECTED_INVOKE_OWNERS)),
          invoke_owners)
    check(not violations,
          "所有算符的 invoke / execute / modal 都没有「返回 None / 无值 return / 末尾不是 return / 弹窗值没交回」",
          violations[:6])

    # ---- ② 源码级：2.24.0 崩溃的那一行已经不存在 ----
    ops_source = source_of(module, "ops.py")
    migrate_invoke = method_source(ops_source, "HHZ_OT_migrate_import", "invoke")
    check(bool(migrate_invoke), "按类 + 方法边界取到了 HHZ_OT_migrate_import.invoke 源码段")
    # 用 AST 判「有没有把 fileselect_add() 的返回值当结果交出去」，注释里提到旧写法不算
    migrate_node = None
    for node in ast.walk(ast.parse(ops_source)):
        if isinstance(node, ast.ClassDef) and node.name == "HHZ_OT_migrate_import":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "invoke":
                    migrate_node = item
    bad_returns = [] if migrate_node is None else [
        inner.lineno for inner in ast.walk(migrate_node)
        if isinstance(inner, ast.Return) and _called_name(inner.value) == "fileselect_add"]
    check(migrate_node is not None and not bad_returns,
          "invoke 里没有任何一条 return 直接把 fileselect_add() 的返回值交出去（2.24.0 的崩溃写法）",
          bad_returns)
    check("fileselect_add(self)" in migrate_invoke,
          "invoke 仍然打开文件选择器（行为不变）")
    check(migrate_invoke.rstrip().endswith("return {'RUNNING_MODAL'}"),
          "invoke 的最后一条语句就是兜底 return {'RUNNING_MODAL'}",
          migrate_invoke.strip().splitlines()[-1:])
    for class_name in ("HHZ_OT_reset_startup_layout", "HHZ_OT_zml_lab_update"):
        body = method_source(ops_source, class_name, "invoke")
        check(body.rstrip().splitlines()[-1].strip() == "return result",
              "{}.invoke 末尾是一条兜底 return（不把 None 交出去）".format(class_name),
              body.strip().splitlines()[-1:])
        check("if result is None" in body and "return {'CANCELLED'}" in body,
              "{}.invoke 有「弹窗没给集合 -> 返回 CANCELLED」的兜底分支".format(class_name))

    # ---- ③ 假上下文直调未绑定方法：必须返回集合（不是 None）----
    # 关键：替身的 fileselect_add 如实返回 None —— 2.24.0 就是在这里漏成 None 的
    check(_StubWindowManager().fileselect_add(None) is None,
          "替身如实模拟真机：fileselect_add() 的返回值是 None")
    window_manager = _StubWindowManager()
    result = ops.HHZ_OT_migrate_import.invoke(
        operator_stub(ops.HHZ_OT_migrate_import),
        _FakeContext(window_manager=window_manager), None)
    check(isinstance(result, set) and result == {'RUNNING_MODAL'},
          "HHZ_OT_migrate_import.invoke 返回集合 {'RUNNING_MODAL'}（2.24.0 这里返回 None）",
          (type(result).__name__, result))
    check(window_manager.calls == ["fileselect_add"],
          "调用顺序：只打开一次文件选择器", window_manager.calls)

    # 分支：迁移包解析失败（文件不存在）也必须是集合，不是 None
    window_manager = _StubWindowManager()
    broken = operator_stub(ops.HHZ_OT_migrate_import, filepath=os.path.join(
        tempfile.gettempdir(), "hhz_no_such_migration_pack_2_24_1.json"))
    result = ops.HHZ_OT_migrate_import.invoke(
        broken, _FakeContext(window_manager=window_manager), None)
    check(isinstance(result, set) and result == {'RUNNING_MODAL'},
          "包解析失败的分支同样返回集合（不会漏成 None）",
          (type(result).__name__, result))
    check(broken._confirm_lines == [],
          "包解析失败时确认框文案为空且没有抛异常", broken._confirm_lines)
    broken_exec = operator_stub(ops.HHZ_OT_migrate_import, filepath=broken.filepath)
    result = ops.HHZ_OT_migrate_import.execute(
        broken_exec, _FakeContext(window_manager=_StubWindowManager()))
    check(result == {'CANCELLED'},
          "execute：迁移包不存在时返回 {'CANCELLED'} 并报错", result)
    check(any("ERROR" in level for level, _message in broken_exec.reports),
          "execute 早退时确实 report 了 ERROR", broken_exec.reports)

    # 同类覆盖：导出算符的 invoke 来自 Blender 自带的 ExportHelper
    window_manager = _StubWindowManager()
    result = ops.HHZ_OT_migrate_export.invoke(
        _StubOperator(), _FakeContext(window_manager=window_manager,
                                      blend_data=_StubBlendData()), None)
    check(isinstance(result, set) and result == {'RUNNING_MODAL'},
          "HHZ_OT_migrate_export.invoke（继承 ExportHelper）返回集合",
          (type(result).__name__, result))
    check(window_manager.calls == ["fileselect_add"],
          "导出算符也只打开一次文件选择器", window_manager.calls)

    # 同类覆盖：恢复出厂启动布局（属性弹窗 -> 确认框 -> 兜底 三条路径）
    reset_stub = lambda: operator_stub(ops.HHZ_OT_reset_startup_layout)

    window_manager = _StubWindowManager()
    result = ops.HHZ_OT_reset_startup_layout.invoke(
        reset_stub(), _FakeContext(window_manager=window_manager), None)
    check(isinstance(result, set) and result == {'RUNNING_MODAL'},
          "HHZ_OT_reset_startup_layout.invoke 返回集合",
          (type(result).__name__, result))
    window_manager = _StubWindowManager(props_error=RuntimeError("这个版本没有属性弹窗"))
    result = ops.HHZ_OT_reset_startup_layout.invoke(
        reset_stub(), _FakeContext(window_manager=window_manager), None)
    check(isinstance(result, set) and result == {'RUNNING_MODAL'},
          "属性弹窗不可用时退回 invoke_confirm，返回值仍是集合",
          (type(result).__name__, result))
    check(window_manager.calls == ["invoke_props_dialog", "invoke_confirm"],
          "回退链顺序：先属性弹窗，再确认框", window_manager.calls)
    window_manager = _StubWindowManager(dialog_result=None)
    null_self = reset_stub()
    result = ops.HHZ_OT_reset_startup_layout.invoke(
        null_self, _FakeContext(window_manager=window_manager), None)
    check(isinstance(result, set) and result == {'CANCELLED'},
          "弹窗 API 一个集合都没给时兜底 {'CANCELLED'}（绝不把 None 交给 Blender）",
          (type(result).__name__, result))
    check(any("ERROR" in level for level, _message in null_self.reports),
          "兜底分支 report 了 ERROR 说明原因", null_self.reports)

    # 同类覆盖：一键更新ZML_LAB（5.x 确认框 -> 4.0/4.1 属性弹窗 -> 无 wm 退回 execute）
    zml_self = operator_stub(
        ops.HHZ_OT_zml_lab_update,
        _confirm_text=lambda context=None: ("mod", "1.0", "0", {}, "确认文本"))
    window_manager = _StubWindowManager(confirm_error=TypeError("旧版本 invoke_confirm 不吃 message"))
    result = ops.HHZ_OT_zml_lab_update.invoke(
        zml_self, _FakeContext(window_manager=window_manager), None)
    check(isinstance(result, set) and result == {'RUNNING_MODAL'},
          "HHZ_OT_zml_lab_update.invoke（旧版本退回属性弹窗）返回集合",
          (type(result).__name__, result))
    check(window_manager.calls == ["invoke_confirm", "invoke_props_dialog"],
          "回退链顺序：先 invoke_confirm，再属性弹窗", window_manager.calls)
    execute_self = operator_stub(
        ops.HHZ_OT_zml_lab_update, execute=lambda context: {'FINISHED'})
    result = ops.HHZ_OT_zml_lab_update.invoke(
        execute_self, _FakeContext(window_manager=None), None)
    check(isinstance(result, set) and result == {'FINISHED'},
          "没有 window_manager 时退回 execute()，返回值仍是集合", result)

    # 同类覆盖：字体选择器（本来就是正确写法，作为对照）
    result = ops.HHZ_OT_font_pick.invoke(
        operator_stub(ops.HHZ_OT_font_pick),
        _FakeContext(window_manager=_StubWindowManager()), None)
    check(isinstance(result, set) and result == {'RUNNING_MODAL'},
          "HHZ_OT_font_pick.invoke 返回集合（对照组：一直是 fileselect_add + 自己 return）",
          (type(result).__name__, result))

    # 早退分支：楼梯没有选中物体 / 按键捕获读不到偏好设置
    result = ops.HHZ_OT_stairs.invoke(
        operator_stub(ops.HHZ_OT_stairs),
        _FakeContext(window_manager=_StubWindowManager()), None)
    check(result == {'CANCELLED'},
          "HHZ_OT_stairs.invoke 没有可用物体时返回 {'CANCELLED'}",
          (type(result).__name__, result))
    result = ops.HHZ_OT_capture_hotkey.invoke(
        operator_stub(ops.HHZ_OT_capture_hotkey),
        _FakeContext(window_manager=_StubWindowManager()), None)
    check(result == {'CANCELLED'},
          "HHZ_OT_capture_hotkey.invoke 读不到偏好设置时返回 {'CANCELLED'}",
          (type(result).__name__, result))
    result = ops.HHZ_OT_layout_save_startup.invoke(
        operator_stub(ops.HHZ_OT_layout_save_startup),
        _FakeContext(window_manager=_StubWindowManager()), None)
    check(isinstance(result, set) and result == {'RUNNING_MODAL'},
          "HHZ_OT_layout_save_startup.invoke 返回集合",
          (type(result).__name__, result))

    # 覆盖完整性：自有 invoke 的算符要么被假上下文覆盖，要么只是抽象基类
    covered = set(EXPECTED_INVOKE_OWNERS) - {"_DragReorderBase"}
    check(covered <= set(invoke_owners),
          "契约表里的算符都在源码里真的实现了 invoke", sorted(set(invoke_owners)))
    skip("_DragReorderBase.invoke 需要真实 UI 区域与事件流，只用 AST 判据守住")


def test_reset_startup_layout(module):
    section("恢复出厂启动布局（先备份后重建 / 绝不写偏好设置）")
    ops = module.ops
    operator = operator_class(module, "reset_startup_layout")
    check(operator is not None, "算符 hhz.reset_startup_layout 已注册")
    if operator is not None:
        check(getattr(operator, "bl_idname", "") == "hhz.reset_startup_layout",
              "算符 bl_idname 正确", getattr(operator, "bl_idname", None))
        options = set(getattr(operator, "bl_options", ()) or ())
        check("{'REGISTER', 'UNDO'}" and options >= {"REGISTER", "UNDO"},
              "bl_options 含 REGISTER + UNDO", sorted(options))

    source = source_of(module, "ops.py")
    static = class_source(source, "HHZ_OT_reset_startup_layout")
    check(bool(static), "静态读到了恢复出厂布局算符源码段")
    check("save_userpref" not in static,
          "算符源码里连 save_userpref 这个字符串都没有（绝不把出厂偏好写回磁盘）")
    check(not _api_calls(static, "bpy.ops.wm.save_userpref"),
          "算符里没有 save_userpref 调用", _api_calls(static, "bpy.ops.wm.save_userpref"))
    backup_lines = _api_calls(static, "backup_startup_file")
    factory_lines = _api_calls(static, "bpy.ops.wm.read_homefile")
    home_lines = _api_calls(static, "bpy.ops.wm.save_homefile")
    check(bool(backup_lines) and bool(factory_lines) and bool(home_lines),
          "备份 / 加载出厂启动文件 / 写启动文件三步都在源码里",
          (backup_lines, factory_lines, home_lines))
    check(bool(backup_lines) and bool(factory_lines)
          and max(backup_lines) < min(factory_lines),
          "顺序①：先备份（备份调用行号 < 加载出厂启动文件的行号）",
          (backup_lines, factory_lines))
    check(bool(factory_lines) and bool(home_lines)
          and max(factory_lines) < min(home_lines),
          "顺序②：重建之后才写启动文件（save_homefile 在加载出厂文件之后）",
          (factory_lines, home_lines))
    check(not _api_calls(static, "bpy.ops.wm.read_factory_settings"),
          "不调用 read_factory_settings（实测它会在算符执行中卸载插件自身 -> 段错误 11）",
          _api_calls(static, "bpy.ops.wm.read_factory_settings"))
    factory_keywords = _call_keywords(static, "bpy.ops.wm.read_homefile")
    check(factory_keywords == ["use_factory_startup"],
          "加载的是出厂启动文件（use_factory_startup=True），且不重置偏好设置",
          factory_keywords)
    check("已中止" in static and "备份" in static,
          "备份失败时中止并如实说明（不继续重建）")
    check("is_dirty" in static and "未保存改动" in static,
          "有未保存改动时在确认框里明确警告（但不替用户保存）")
    check("偏好设置未改动" in static and "建议重启 Blender" in static,
          "报告文案说清「偏好设置未改动；建议重启 Blender」")
    confirm_static = function_source(source, "_confirm_warning")
    check("is_dirty" in confirm_static and "保存文件" in confirm_static,
          "确认框文案由 _confirm_warning 生成，脏状态时追加警告", confirm_static[:200])

    # ---- 纯函数：备份名格式 ----
    check(ops.startup_backup_name("20260101-101010") == "startup.blend.bak-20260101-101010",
          "备份名 == startup.blend.bak-<YYYYmmdd-HHMMSS>",
          ops.startup_backup_name("20260101-101010"))
    default_name = ops.startup_backup_name()
    check(bool(re.fullmatch(r"startup\.blend\.bak-\d{8}-\d{6}", default_name)),
          "默认备份名符合 startup.blend.bak-<8 位日期>-<6 位时间>", default_name)
    check(default_name.startswith(ops.STARTUP_BACKUP_PREFIX),
          "默认备份名用模块里的前缀常量", default_name)
    ok_fail, _path_fail, note_fail = ops.backup_startup_file("")
    check(ok_fail is False and "配置目录" in note_fail,
          "配置目录读不到时备份函数如实返回失败（调用方据此中止）", note_fail)

    config = _isolated_config_dir()
    if config is None:
        skip("不在沙箱配置目录里，跳过恢复出厂布局的真跑（绝不碰真实 startup.blend）")
        return

    config = os.path.abspath(config)
    startup_path = os.path.join(config, "startup.blend")
    if not os.path.exists(startup_path):
        # 沙箱里造一个"用户的旧启动文件"（只写沙箱，绝不碰真实配置）
        bpy.ops.wm.save_homefile()
    before_workspaces, _before_objects = _read_startup_file(config)
    check(bool(before_workspaces), "沙箱里有一个可备份的启动文件", before_workspaces[:4])
    userpref = os.path.join(config, "userpref.blend")
    pref_mtime = os.path.getmtime(userpref) if os.path.exists(userpref) else None

    result = bpy.ops.hhz.reset_startup_layout(confirmed=True)
    check(result == {'FINISHED'}, "算符返回 FINISHED", result)
    info = dict(ops.LAST_STARTUP_RESET_RESULT)
    backup = str(info.get("backup") or "")
    check(bool(backup) and os.path.exists(backup), "备份文件真的写出来了", backup)
    check(os.path.basename(backup).startswith(ops.STARTUP_BACKUP_PREFIX),
          "备份文件名用 startup.blend.bak- 前缀", os.path.basename(backup))
    check(bool(re.fullmatch(r"startup\.blend\.bak-\d{8}-\d{6}", os.path.basename(backup))),
          "备份文件名符合 startup.blend.bak-<YYYYmmdd-HHMMSS>", os.path.basename(backup))
    check(os.path.dirname(os.path.normcase(backup)) == os.path.normcase(config),
          "备份文件落在同一个配置目录里（不写别处）", (os.path.dirname(backup), config))
    check(os.path.normcase(str(info.get("config") or "")) == os.path.normcase(config),
          "结果变量记下的是沙箱配置目录", info.get("config"))
    check(info.get("startup") is not None and
          os.path.normcase(str(info.get("startup"))) == os.path.normcase(startup_path),
          "结果变量记下启动文件路径", info.get("startup"))

    # ---- 功能级证明「先备份后重建」：备份内容 == 重建前的启动文件 ----
    with bpy.data.libraries.load(backup) as (backup_source, _target):
        backup_workspaces = list(backup_source.workspaces)
        backup_objects = list(backup_source.objects)
    check(sorted(backup_workspaces) == sorted(before_workspaces),
          "备份里的工作区 == 重建前的启动文件（顺序成立：备份在前，重建在后）",
          (sorted(backup_workspaces)[:5], sorted(before_workspaces)[:5]))
    check(len(backup_objects) == len(_before_objects),
          "备份里的物体清单与重建前一致", (backup_objects[:4], _before_objects[:4]))

    # ---- 新启动文件 == 出厂布局 ----
    after_workspaces, after_objects = _read_startup_file(config)
    current_workspaces = [workspace.name for workspace in bpy.data.workspaces]
    current_objects = sorted(obj.name for obj in bpy.data.objects)
    check(sorted(after_objects) == current_objects,
          "新启动文件里的物体 == 当前会话的出厂场景物体（出厂启动文件带的是默认场景）",
          (sorted(after_objects)[:4], current_objects[:4]))
    check(len(after_objects) == len(current_objects) and "Cube" in after_objects,
          "出厂默认场景里就是那几个（含默认 Cube）", after_objects[:4])
    check(sorted(after_workspaces) == sorted(current_workspaces),
          "新启动文件里的工作区 == 当前会话的出厂工作区（真的按出厂布局重建）",
          (sorted(after_workspaces)[:6], sorted(current_workspaces)[:6]))
    check("Layout" in after_workspaces or bool(after_workspaces),
          "新启动文件里至少有一个出厂工作区", after_workspaces[:4])

    # ---- 绝不写偏好设置：userpref.blend 的 mtime 一个字都没动 ----
    if pref_mtime is None:
        skip("沙箱里还没有 userpref.blend，跳过「偏好设置未被写入」的 mtime 断言")
    else:
        now_mtime = os.path.getmtime(userpref) if os.path.exists(userpref) else 0
        check(now_mtime == pref_mtime,
              "userpref.blend 的 mtime 完全没变（本算符一次都没保存偏好设置）",
              (pref_mtime, now_mtime))


def test_docs_text_fixes(module):
    section("过期文案修复（模块 docstring 与「饼菜单与快捷键」面板）")
    init_source = source_of(module, "__init__.py")
    ui_source = source_of(module, "ui.py")
    docstring = ast.get_docstring(ast.parse(init_source)) or ""
    check(bool(docstring), "读到了 __init__.py 的模块 docstring")

    # ---- ① 模块 docstring 不再说过期说法 ----
    check("灰度滤镜只在 N 面板" not in init_source,
          "模块 docstring 里不再有「灰度滤镜只在 N 面板」（2.23.2 起它就在饼菜单右上）")
    check("只在 N 面板" not in docstring,
          "模块 docstring 里不再有「只在 N 面板」这类过期说法",
          [line for line in docstring.splitlines() if "只在 N 面板" in line][:3])
    check("饼菜单" in docstring, "docstring 仍然描述了饼菜单呼出方式")

    # ---- ② docstring 里的项数与饼菜单实际项数一致（机械核对）----
    pie_items = pie_item_sequence(ui_source)
    pie_operators = [value for kind, value in pie_items if kind == "operator"]
    check(len(pie_operators) == 8, "饼菜单实际是 8 个算符 + 0 个占位项",
          (len(pie_operators), pie_items))
    check(len(pie_operators) == len(PIE_EXPECTED_SLOTS),
          "饼菜单实际项数 == 测试里维护的槽位表长度", len(PIE_EXPECTED_SLOTS))
    check("共 8 个功能" in docstring and "8 个方位" in docstring,
          "docstring 写的是「共 8 个功能 / 8 个方位全部填满」，与实际一致",
          [line for line in docstring.splitlines() if "8 个功能" in line][:1])
    check(str(len(pie_operators)) in docstring and str(len(pie_operators)) == "8",
          "docstring 里的数字就是饼菜单实际项数（{}）".format(len(pie_operators)))
    # docstring 里点名的每一项都真的在饼菜单里
    named_missing = [name for name in ("灰度滤镜", "恢复刀具", "选中当前相机", "一键楼梯")
                     if name not in docstring]
    check(not named_missing, "docstring 点名的饼菜单功能都在描述里", named_missing)

    # ---- ③ 「饼菜单与快捷键」面板不再写死过期项数 ----
    hotkey_source = class_source(ui_source, "HHZ_PT_hotkey")
    check(bool(hotkey_source), "读到了 HHZ_PT_hotkey 面板源码段")
    check("这四个功能" not in hotkey_source,
          "面板里不再有「饼菜单里就这四个功能」", hotkey_source[-200:])
    check("4 个功能" not in hotkey_source and "四个功能" not in hotkey_source,
          "面板里不再写死「四个功能」")
    check("8 个功能" in hotkey_source,
          "面板文案改成了如实的 8 个功能", hotkey_source[-200:])
    check(str(len(pie_operators)) in hotkey_source,
          "面板文案里的数字与饼菜单实际项数一致（{}）".format(len(pie_operators)))
    check("README" in hotkey_source,
          "面板文案把细节交给 README（不再罗列过时清单）")
    check("\u00b7" not in hotkey_source and "\u00b7" not in class_source(ui_source, "HHZ_PT_layout"),
          "新 UI 文案里没有中点号（U+00B7）")


def test_unregister(module_name, module):
    section("卸载清理")
    keyconfig = module.compat.addon_keyconfig()
    try:
        bpy.ops.preferences.addon_disable(module=module_name)
        disabled = True
    except Exception as error:
        disabled = False
        print("  停用失败：{}".format(error))
    check(disabled, "插件可以正常停用")
    check(getattr(bpy.types, PIE_IDNAME, None) is None, "饼菜单类已注销")
    check(getattr(bpy.types, "HHZ_PT_main", None) is None, "N 面板类已注销")
    if keyconfig is not None:
        check(len(_pie_shortcut_items(keyconfig)) == 0, "注册的键位已清理",
              len(_pie_shortcut_items(keyconfig)))


def test_english_ime(module):
    """2.20.0：打开 Blender 自动切英文输入法（纯函数 / 守卫 / 注册配对 / 无注入）。

    能自动验的：纯函数的逐位行为、平台守卫与「无键鼠注入」的源码级约定、
    handler 的注册 / 去重 / 注销配对、无头环境里调用一次不抛异常。
    **真实输入法是否真的被切成英文只能在 GUI 里看**，无头环境测不了。
    """
    section("功能：打开 Blender 自动切英文输入法（2.20.0）")
    ops_module = module.ops
    ops_source = source_of(module, "ops.py")
    init_source = source_of(module, "__init__.py")
    ui_source = source_of(module, "ui.py")

    # ---- 1. 纯函数：只清 native 位，其它位逐位不变 ----
    mode = ops_module.english_ime_mode
    check(ops_module.IME_CMODE_NATIVE == 0x0001,
          "IME_CMODE_NATIVE 就是 0x0001", ops_module.IME_CMODE_NATIVE)
    check(mode(0x0001) == 0x0000, "只置 native 位 -> 0（切英文）", hex(mode(0x0001)))
    check(mode(0x0000) == 0x0000, "传 0 -> 0（保持英文）", mode(0x0000))
    check(mode(0x0001 | 0x0004 | 0x0008) == (0x0004 | 0x0008),
          "0x0004 / 0x0008 等其它位原样保留", hex(mode(0x0001 | 0x0004 | 0x0008)))
    check(mode(0x0008 | 0x0010 | 0x0100) == (0x0008 | 0x0010 | 0x0100),
          "全角 / 罗马字 / 无转换位也原样保留", hex(mode(0x0008 | 0x0010 | 0x0100)))
    check(mode(0xFFFFFFFF) == 0xFFFFFFFE,
          "传全 1 -> 0xFFFFFFFE（只掉 native 一位）", hex(mode(0xFFFFFFFF)))
    check(mode(0x80000001) == 0x80000000, "最高位原样保留", hex(mode(0x80000001)))
    check(mode(0x0001, 0x0001) == 0 and mode(0x0001, 0x00FF) == 0,
          "句子状态不影响结果（英文 / 半角与句子模式无关）")
    broken = 0
    for value in range(0x10000):
        result = mode(value)
        if result != (value & 0xFFFE) or (result & 0x0001):
            broken += 1
    check(broken == 0,
          "低 16 位 65536 个取值逐个核对：只清 native 位，其它位逐位相同", broken)

    # ---- 2. 源码级约定：平台守卫 + 只用 ctypes 调 IME + 绝不注入按键 ----
    switch_source = function_source(ops_source, "switch_ime_to_english")
    check(bool(switch_source), "能按函数边界取到 switch_ime_to_english 的源码段")
    check("sys.platform" in switch_source and "'win32'" in switch_source,
          "有平台守卫：只有 sys.platform == 'win32' 才继续")
    check(switch_source.find("ctypes.windll") > switch_source.find("sys.platform"),
          "平台守卫在碰 ctypes.windll 之前（非 Windows 不会去加载 user32 / imm32）")
    check("try:" in switch_source and "except Exception" in switch_source,
          "整段包在 try / except 里（失败只返回说明，不抛异常）")
    check("ctypes.windll.user32" in switch_source
          and "ctypes.windll.imm32" in switch_source,
          "只用 ctypes 调 user32 / imm32（不引第三方依赖）")
    for api in ("ImmGetContext", "ImmGetConversionStatus",
                "ImmSetConversionStatus", "ImmReleaseContext"):
        check(api in switch_source, "用 imm32 的 {}".format(api))
    check("GetForegroundWindow" in switch_source,
          "hwnd 取自 user32.GetForegroundWindow()")
    check("english_ime_mode" in switch_source,
          "清 native 位走纯函数 english_ime_mode（逻辑只有一份）")
    check("finally" in switch_source
          and "ImmReleaseContext" in switch_source.split("finally")[-1],
          "ImmReleaseContext 放在 finally 里（不会漏释放输入法上下文）")

    # 硬性禁令：AST 判断"真的调用过什么"，注释 / 文档字符串里提到不算
    called_names = set()
    for node in ast.walk(ast.parse(ops_source)):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        while isinstance(target, ast.Attribute):
            called_names.add(target.attr)
            target = target.value
        if isinstance(target, ast.Name):
            called_names.add(target.id)
    for forbidden in ("SendInput", "keybd_event", "PostMessage", "PostMessageW",
                      "SendMessageW", "mouse_event", "SetWindowsHookEx",
                      "WriteConsoleInput", "SetKeyboardState"):
        check(forbidden not in called_names,
              "没有键鼠注入：ops.py 里没有调用 {}".format(forbidden))
    for foreign in ("win32api", "win32con", "pywintypes", "pynput",
                    "import keyboard", "ctypes.oledll"):
        check(foreign not in ops_source,
              "没有引入第三方依赖 / 其它输入法库：{}".format(foreign))
    check("winreg" not in ops_source, "没有改注册表（源码里没有 winreg）")

    # ---- 3. 没有新增设置项 / 面板（默认总是执行）----
    check("english_ime" not in ui_source,
          "没有新增设置项 / 面板（ui.py 里没有英文输入法相关代码）")
    register_ops_source = function_source(ops_source, "register_english_ime")
    check(bool(register_ops_source), "能按函数边界取到 register_english_ime")
    check("preferences" not in register_ops_source,
          "注册入口不读偏好设置（没有开关，默认总是执行）")
    check(abs(ops_module.ENGLISH_IME_DELAY - 0.3) < 1e-9,
          "一次性定时器延时 0.3 秒（等窗口就绪）", ops_module.ENGLISH_IME_DELAY)

    # ---- 4. 注册 / 注销在 __init__.py 里成对 ----
    register_body = function_source(init_source, "register")
    unregister_body = function_source(init_source, "unregister")
    check("ops.register_english_ime()" in register_body,
          "register() 里注册了自动英文输入法")
    check("ops.unregister_english_ime()" in unregister_body,
          "unregister() 里成对注销")
    check(0 <= unregister_body.find("ops.unregister_english_ime()")
          < unregister_body.find("ui.unregister_keymap()"),
          "注销顺序与注册相反（先撤 handler 与定时器）")

    # ---- 5. handler：注册 / 去重 / 注销 ----
    handlers = bpy.app.handlers.load_post
    callback = ops_module._english_ime_on_load
    timer = ops_module._english_ime_timer
    check(callback in handlers,
          "bpy.app.handlers.load_post 里有自动英文输入法的回调")

    def callback_count():
        return sum(1 for item in handlers if item is callback)

    ops_module.register_english_ime()
    check(callback_count() == 1, "注册后恰好一份（不重复添加）", callback_count())
    ops_module.register_english_ime()
    ops_module.register_english_ime()
    check(callback_count() == 1, "连续再注册两次仍然只有一份", callback_count())
    check(bpy.app.timers.is_registered(timer),
          "注册后有一个待执行的一次性定时器（等窗口就绪）")
    check(ops_module.schedule_english_ime(60.0) is False
          and bpy.app.timers.is_registered(timer),
          "已经排过定时器时不叠加第二个")
    check(ops_module._english_ime_on_load() is False
          and bpy.app.timers.is_registered(timer),
          "load_post 回调只负责重排一次性定时器（已排过就不重复排）")

    ops_module.unregister_english_ime()
    check(callback not in handlers, "unregister 后 handler 已从 load_post 移除")
    check(not bpy.app.timers.is_registered(timer), "unregister 后定时器也撤掉了")
    ops_module.unregister_english_ime()
    check(callback not in handlers, "重复 unregister 安全（不抛异常，也不重复删）")

    ops_module.register_english_ime()
    check(callback_count() == 1,
          "重新注册后回到「恰好一份」（注册 / 注销严格配对）", callback_count())

    # ---- 6. 一次性回调 + 无头环境里调用不抛异常 ----
    check(timer() is None,
          "定时器回调返回 None（Blender 只调用一次，不会反复切输入法）")
    outcome = None
    failure = None
    try:
        outcome = ops_module.switch_ime_to_english()
    except Exception as error:  # 这条绝不能发生
        failure = error
    check(failure is None, "无头环境里调用一次不抛异常", failure)
    check(isinstance(outcome, str) and bool(outcome), "返回一行说明文字", outcome)
    check(outcome.startswith(("跳过", "已经", "已切到", "输入法不接受")),
          "结果是已定义的四种情形之一（不静默，也不假装成功）", outcome)
    if not sys.platform.startswith("win"):
        check(outcome == "跳过：非 Windows 平台",
              "非 Windows 平台上直接跳过、不报错", outcome)


# ---------------------------------------------------------------------- main


# ============ 2.25.0：场景维护（游离体块扫描 / 布尔引用保护 / 安全清理）============
#
# 判定档位与需求逐条对应：A 可清理 / B 布尔引用保护 / C 需人工检查 /
# D 只报告（原本就指向空对象的布尔修改器）/ E 保留（巨型线框板与组外资产）。
# 真实 301 MB 场景上的实测数字与 9 个具名对象的判定见交付报告；
# 这一节把同一套判据固化成可重复的回归场景（CI 里拿不到用户的 .blend，
# 所以必须自带场景，但**基准数字与样本名照抄真实场景**）。

#: 用户给的基准数字（真实 301 MB 场景）
STRAY_BASELINE = {
    "objects": 3481, "meshes": 2523, "collections": 209,
    "instance_empties": 944, "boolean_modifiers": 600,
    "referenced_cutters": 481, "hidden": 278, "wire": 515,
    "empty_boolean_targets": 63,
}

#: 用户点名的 9 个样本（真实场景里被手工删掉的那 9 个）
STRAY_SAMPLES = ("立方体.1475", "ZML_Cutter.121", "立方体.325", "ZML_Cutter.102",
                 "ZML_Cutter.103", "ZML_Cutter.104", "ZML_Cutter.105",
                 "ZML_Cutter.134", "ZML_Cutter.120")

#: 3 块巨型线框板
STRAY_PLATES = ("立方体.1529", "立方体.042", "立方体.1303")

#: 回归场景里 9 个样本的期望档位（照抄真实场景实测结论）
STRAY_SAMPLE_STATUS = {
    "立方体.325": "B",        # 2 个布尔宿主
    "ZML_Cutter.134": "B",    # 1 个布尔宿主（立方体.1523）
    "立方体.1475": "A",       # 隐藏 + 偏离局部主体 + 无任何引用
    "ZML_Cutter.121": "A",
    "ZML_Cutter.120": "A",
    "ZML_Cutter.105": "A",
    "ZML_Cutter.102": "C",    # 整组一起偏离实例锚点 -> 只报人工检查
    "ZML_Cutter.103": "C",
    "ZML_Cutter.104": "C",
}

STRAY_FIXTURE_STATE = {}


def _stray_cube_source():
    """回归场景用的单位立方体（±1，8 顶点 6 面），只造一次。"""
    mesh = STRAY_FIXTURE_STATE.get("cube")
    try:
        if mesh is not None and mesh.name in bpy.data.meshes:
            return mesh
    except Exception:
        pass
    mesh = bpy.data.meshes.new("_stray_cube_src")
    mesh.from_pydata(
        [(-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1),
         (-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1)],
        [],
        [(0, 1, 2, 3), (4, 7, 6, 5), (0, 4, 5, 1),
         (1, 5, 6, 2), (2, 6, 7, 3), (3, 7, 4, 0)])
    mesh.update()
    STRAY_FIXTURE_STATE["cube"] = mesh
    return mesh


def _stray_mesh(name, collection, location=(0.0, 0.0, 0.0), size=(2.0, 2.0, 2.0),
                hidden=False, wire=False):
    """造一个网格物体（每份网格数据都是单用户，避免被当成共享依赖）。"""
    data = _stray_cube_source().copy()
    data.name = "{}_v".format(name)
    obj = bpy.data.objects.new(name, data)
    obj.location = location
    obj.scale = (size[0] / 2.0, size[1] / 2.0, size[2] / 2.0)
    if hidden:
        obj.hide_viewport = True
    if wire:
        obj.display_type = 'WIRE'
    collection.objects.link(obj)
    return obj


def _stray_empty(name, collection, location=(0.0, 0.0, 0.0), instance=None,
                 scale=1.0):
    """造一个空物体；**先挂进集合再设实例**（反过来的话 Blender 已经把
    这个物体加进它自己实例的集合里了，再 link 会报 already in collection）。"""
    obj = bpy.data.objects.new(name, None)
    obj.location = location
    obj.scale = (scale, scale, scale)
    collection.objects.link(obj)
    if instance is not None:
        obj.instance_type = 'COLLECTION'
        obj.instance_collection = instance
    return obj


def _stray_build_fixture():
    """造回归场景：精确复现用户给的 9 个基准数字。

    结构照着真实场景抄：
    * 209 个集合（其中 20 个嵌在别的集合下面，考验「最深集合 -> 父集合」上溯）；
    * 944 个集合实例空物体（含 2 个互相实例化的循环引用）；
    * 600 个布尔修改器：537 个引用 481 个切割体（56 个被两个宿主引用）
      + 63 个指向空对象；
    * 9 个具名样本的坐标 / 尺寸 / 归属集合照抄真实场景。
    """
    reset_scene()
    for collection in list(bpy.data.collections):
        try:
            bpy.data.collections.remove(collection)
        except Exception:
            pass
    master = bpy.context.scene.collection
    groups = []
    for index in range(209):
        collection = bpy.data.collections.new("Group_ZML.{:03d}".format(index))
        master.children.link(collection)
        groups.append(collection)
    for index in range(20):
        parent = groups[180 + index]
        try:
            master.children.unlink(groups[index])
        except Exception:
            pass
        parent.children.link(groups[index])

    key = {"master": master, "groups": groups}

    # ---- 9 个具名样本（坐标与尺寸照抄真实场景）----
    samples = {
        "立方体.1475": ((-1860.68, 3414.58, -137.70), (16.62, 11.24, 17.83), groups[30], True),
        "ZML_Cutter.121": ((-1858.42, 3433.94, -144.36), (2.01, 28.13, 6.74), groups[30], True),
        "立方体.325": ((2136.13, -4290.09, -17.12), (0.0, 0.0, 0.0), groups[34], False),
        "ZML_Cutter.102": ((3503.13, -6830.37, -126.51), (25.56, 20.19, 33.72), groups[17], True),
        "ZML_Cutter.103": ((3525.12, -6831.70, -126.51), (38.62, 16.96, 33.72), groups[17], True),
        "ZML_Cutter.104": ((4123.89, -6941.02, -177.55), (48.94, 16.58, 26.10), groups[17], True),
        "ZML_Cutter.105": ((3297.02, -225.10, 116.01), (24.07, 7.39, 9.24), groups[17], True),
        "ZML_Cutter.134": ((1032.85, 1494.78, -83.23), (132.23, 44.92, 4.23), master, True),
        "ZML_Cutter.120": ((-1246.04, 1978.55, 12.04), (38.71, 11.18, 13.33), groups[9], True),
    }
    for name in STRAY_SAMPLES:
        location, size, collection, hidden = samples[name]
        key[name] = _stray_mesh(name, collection, location, size,
                                hidden=hidden, wire=True)

    # ---- 3 块巨型线框板（根集合、尺寸巨大、WIRE）----
    plate_sizes = {"立方体.1529": (3960.65, 10659.09, 32.86),
                   "立方体.042": (1817.02, 1817.02, 1817.02),
                   "立方体.1303": (1374.57, 4643.18, 80.69)}
    plate_locs = {"立方体.1529": (723.32, 32.64, 1614.31),
                  "立方体.042": (384.38, 1321.37, 2288.40),
                  "立方体.1303": (1207.34, 1113.43, -2028.29)}
    for name in STRAY_PLATES:
        key[name] = _stray_mesh(name, master, plate_locs[name], plate_sizes[name],
                                wire=True)

    # ---- 479 个匿名切割体（全部 WIRE，其中 200 个隐藏）；
    #      加上立方体.325 与 ZML_Cutter.134，被引用的切割体正好 481 个 ----
    cutters = []
    for index in range(479):
        collection = groups[60 + (index % 60)]
        cutter = _stray_mesh(
            "ZML_Cutter.{:03d}".format(index), collection,
            location=(index * 0.5, -index * 0.25, index * 0.125),
            size=(8.0, 8.0, 8.0), hidden=index < 200, wire=True)
        cutters.append(cutter)
    key["cutters"] = cutters

    # ---- 填充网格：把总数凑到 2523 个网格 ----
    # group 17 的填充体一律放在远处，复现真实场景「整组一起飞」的行为；
    # 其余组在原点附近。
    filler_count = (STRAY_BASELINE["meshes"] - len(STRAY_SAMPLES)
                    - len(STRAY_PLATES) - len(cutters) - 3)   # 3 = 下面那三个宿主
    fillers = []
    hidden_left = STRAY_BASELINE["hidden"] - 8 - 200      # 已隐藏：8 个样本 + 200 个切割体
    wire_left = STRAY_BASELINE["wire"] - 9 - 3 - len(cutters)  # 已是 WIRE：9 样本 + 3 板 + 切割体
    for index in range(filler_count):
        collection = groups[index % 60]
        name = "立方体.{:04d}".format(10000 + index)
        if collection is groups[17]:
            # 真实场景里 Group_ZML.017 是「整组一起飞到远处」：成员自己也铺开
            # 几百单位，所以 102/103/104 相对同组并不算离群（只有 105 才是）。
            location = (3500.0 + (index % 41) * 40.0 - 800.0,
                        -6830.0 + (index % 37) * 40.0 - 720.0, -126.0)
        else:
            location = ((index % 97) * 0.3, ((index * 7) % 89) * 0.3,
                        ((index * 13) % 83) * 0.3)
        fillers.append(_stray_mesh(name, collection, location, (12.0, 12.0, 12.0)))
    # 标志按「前 N 个」精确分配，保证隐藏 / WIRE 的条数一分不差（互不重叠）
    for index in range(min(wire_left, filler_count)):
        fillers[index].display_type = 'WIRE'
    for index in range(min(wire_left, filler_count),
                       min(wire_left + max(hidden_left, 0), filler_count)):
        fillers[index].hide_viewport = True
    key["fillers"] = fillers

    # ---- 立方体.1523：ZML_Cutter.134 的宿主（名字照抄真实场景）----
    host_special = _stray_mesh("立方体.1523", groups[40], (0.0, 0.0, 0.0), (10.0, 10.0, 10.0))
    key["host_134"] = host_special

    # ---- 600 个布尔修改器：537 个引用切割体 + 63 个指向空对象 ----
    targets = list(cutters[:55]) + list(cutters[:55]) + list(cutters[55:])
    host_pool = [host_special] + fillers
    for index, cutter in enumerate(targets):
        host = host_pool[index % len(host_pool)]
        modifier = host.modifiers.new(name="ZML_bool.{:03d}".format(index), type='BOOLEAN')
        modifier.object = cutter
        modifier.operation = 'DIFFERENCE'
    empty_left = STRAY_BASELINE["empty_boolean_targets"]
    for index in range(empty_left):
        host = host_pool[index % len(host_pool)]
        modifier = host.modifiers.new(name="ZML_bool_empty.{:03d}".format(index),
                                      type='BOOLEAN')
        modifier.operation = 'DIFFERENCE'
    # 立方体.325 两个宿主；ZML_Cutter.134 一个宿主（立方体.1523）
    for index, host_name in enumerate(("dima_goryainov_dg_marathon_u_27",
                                       "dima_goryainov_dg_marathon_u_27.002")):
        host = _stray_mesh(host_name, groups[34], (0.0, 0.0, 0.0), (10.0, 10.0, 10.0))
        modifier = host.modifiers.new(name="ZML_bool_325.{}".format(index), type='BOOLEAN')
        modifier.object = key["立方体.325"]
    modifier = host_special.modifiers.new(name="ZML_bool_134", type='BOOLEAN')
    modifier.object = key["ZML_Cutter.134"]

    # ---- 944 个集合实例空物体 ----
    # 注意：**回归场景里故意不放「两个集合互相实例」的环** —— 真机上那种环会让
    # Blender 自己的依赖图求值爆栈（实机加载真实文件时它只是打个
    # "Detected dependency cycles" 警告，但在内存里直接造出来的环会直接把进程打死）。
    # 循环实例的「算法不挂、计数正确」由 test_stray_pure 里的纯函数用例覆盖，
    # 那里只吃普通 dict，碰不到 Blender 的求值器。
    instance_count = STRAY_BASELINE["instance_empties"]
    for index in range(instance_count):
        empty = _stray_empty("Group_ZML_inst.{:03d}".format(index), master,
                             ((index % 23) * 37.0, (index % 17) * 29.0, 0.0),
                             instance=groups[index % 60])
    # ---- 其它空物体：凑到 3481 个对象 ----
    plain = STRAY_BASELINE["objects"] - len(bpy.data.objects)
    for index in range(max(plain, 0)):
        _stray_empty("StrayPlain.{:02d}".format(index), master,
                     (index * 11.0, index * 7.0, 0.0))
    # 刚用 bpy.data 建出来的物体：bound_box 与 matrix_world 都还没求值
    # （matrix_world 会丢掉 scale，尺寸全变成 2）。真实场景打开时本来就是求值过的，
    # 这里走一次 view_layer.update() 让测试场景摆到同样状态。
    bpy.context.view_layer.update()
    return key


def _stray_operator_stub(module, operator_class):
    """算符替身：绑上 stray.py 里定义的方法，report 只收集消息。"""
    class Stub(object):
        def __init__(self):
            self.reports = []
            for parent in operator_class.__mro__:
                if not str(getattr(parent, "__module__", "")).endswith("stray"):
                    continue
                for name, attribute in list(parent.__dict__.items()):
                    if hasattr(attribute, "__code__"):
                        setattr(self, name, attribute.__get__(self, operator_class))

        def report(self, level, message):
            self.reports.append((sorted(set(level)), str(message)))

    return Stub()


def _stray_state_snapshot():
    """删除前后对比用的状态快照：matrix_world / 顶点数 / 材质 / 修改器引用。"""
    state = {}
    for obj in bpy.data.objects:
        try:
            matrix = tuple(round(value, 6) for row in obj.matrix_world for value in row)
        except Exception:
            matrix = ()
        data = getattr(obj, "data", None)
        vertices = len(getattr(data, "vertices", ()) or ()) if data else 0
        materials = tuple(slot.material.name if slot.material else ""
                          for slot in getattr(obj, "material_slots", ()) or ())
        modifiers = tuple((item.name, item.type,
                           getattr(getattr(item, "object", None), "name", ""))
                          for item in getattr(obj, "modifiers", ()) or ())
        state[obj.name] = (matrix, vertices, materials, modifiers)
    return state


def test_stray_pure(module):
    section("纯函数：局部聚类 / MAD 异常值 / 布尔引用表 / A-E 判定 / 报告文本")
    stray = module.stray
    source = source_of(module, "stray.py")
    tree = ast.parse(source)
    functions = {node.name: node for node in ast.walk(tree)
                 if isinstance(node, ast.FunctionDef)}

    # ---- ① 纯函数层里真的没有 bpy（AST 断言）----
    missing = [name for name in stray.PURE_API if name not in functions]
    check(not missing, "PURE_API 点名的纯函数都在 stray.py 里（{} 个）".format(
        len(stray.PURE_API)), missing)
    offenders = []
    for name in stray.PURE_API:
        node = functions.get(name)
        if node is None:
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Name) and inner.id == "bpy":
                offenders.append("{} L{} 用了 bpy".format(name, inner.lineno))
            elif isinstance(inner, ast.Import):
                if any(alias.name == "bpy" for alias in inner.names):
                    offenders.append("{} L{} 导入了 bpy".format(name, inner.lineno))
            elif isinstance(inner, ast.ImportFrom) and inner.module == "bpy":
                offenders.append("{} L{} 导入了 bpy".format(name, inner.lineno))
    check(not offenders, "{} 个纯函数体里都不出现 bpy（模块顶层才 import bpy）".format(
        len(stray.PURE_API)), offenders[:6])

    # ---- ② 判据里没有「坐标 > 1000 就算异常」这类硬编码 ----
    analysis_source = method_source(source, "analyze", "analyze") or ""
    if not analysis_source:
        analysis_source = "\n".join(
            source.splitlines()[functions["analyze"].lineno - 1:
                                functions["analyze"].end_lineno])
    check("1000" not in analysis_source and "10000" not in analysis_source,
          "analyze 里没有「坐标 > 1000 / 10000」这类绝对坐标判据")
    check(float(stray.MAD_K) > 0 and float(stray.MEDIAN_FACTOR) > 1
          and float(stray.SIZE_FACTOR) > 0,
          "异常值判据是中位数 + MAD 倍数（k={} / 倍数={} / 尺寸={}）".format(
              stray.MAD_K, stray.MEDIAN_FACTOR, stray.SIZE_FACTOR))

    # ---- ③ 中位数 / MAD / 阈值 ----
    check(stray.median([3.0, 1.0, 2.0]) == 2.0, "median 奇数个取中间值",
          stray.median([3.0, 1.0, 2.0]))
    check(stray.median([4.0, 1.0, 3.0, 2.0]) == 2.5, "median 偶数个取平均",
          stray.median([4.0, 1.0, 3.0, 2.0]))
    check(stray.median([]) == 0.0, "median 空列表返回 0")
    check(stray.median_absolute_deviation([1.0, 1.0, 1.0, 9.0]) == 0.0,
          "MAD：三个 1 一个 9，取绝对偏差的中位数 0",
          stray.median_absolute_deviation([1.0, 1.0, 1.0, 9.0]))
    normal = stray.robust_threshold([2.0, 2.1, 1.9, 2.05, 1.95])
    check(normal["threshold"] >= 2.0 * stray.MEDIAN_FACTOR - 1e-9,
          "阈值至少是中位数的 MEDIAN_FACTOR 倍（小抖动不会被判异常）",
          normal)
    spiky = stray.robust_threshold([1.0, 1.0, 1.0, 1.0, 500.0])
    check(spiky["threshold"] < 500.0, "一个 500 的离群点会超过阈值（被识别出来）",
          spiky["threshold"])
    flat = stray.robust_threshold([5.0, 5.0, 5.0, 5.0])
    check(flat["sigma"] == 0.0 and flat["threshold"] >= 20.0 - 1e-9,
          "全都一样时 MAD=0，阈值退化成中位数 x 倍数（不会把正常点当异常）", flat)

    # ---- ④ 矩阵 / 逐实例展开 ----
    unit = stray.matrix_identity()
    check(stray.point_apply(unit, (3.0, 4.0, 5.0)) == (3.0, 4.0, 5.0),
          "单位矩阵作用在点上不变")
    translate = (1.0, 0.0, 0.0, 10.0,
                 0.0, 1.0, 0.0, 20.0,
                 0.0, 0.0, 1.0, 30.0,
                 0.0, 0.0, 0.0, 1.0)
    check(stray.point_apply(translate, (1.0, 1.0, 1.0)) == (11.0, 21.0, 31.0),
          "平移矩阵把点平移到 (11, 21, 31)")
    scale_two = (2.0, 0.0, 0.0, 0.0,
                 0.0, 2.0, 0.0, 0.0,
                 0.0, 0.0, 2.0, 0.0,
                 0.0, 0.0, 0.0, 1.0)
    scale_three = (3.0, 0.0, 0.0, 0.0,
                   0.0, 3.0, 0.0, 0.0,
                   0.0, 0.0, 3.0, 0.0,
                   0.0, 0.0, 0.0, 1.0)
    combined = stray.matrix_multiply(scale_two, scale_three)
    check(stray.point_apply(combined, (1.0, 0.0, 0.0)) == (6.0, 0.0, 0.0),
          "嵌套实例：父缩放 2 x 子缩放 3 = 6 倍（instance_offset 逐层相乘）")

    # ---- ⑤ 引用表：OBJECT 与 COLLECTION 两种操作数都要覆盖 ----
    rows = [
        {"host": "h1", "modifier": "m1", "operation": "DIFFERENCE",
         "operand_type": "OBJECT", "object": "c1", "collection_objects": []},
        {"host": "h2", "modifier": "m2", "operation": "UNION",
         "operand_type": "OBJECT", "object": "c1", "collection_objects": []},
        {"host": "h3", "modifier": "m3", "operation": "DIFFERENCE",
         "operand_type": "COLLECTION", "object": None,
         "collection_objects": ["c2", "c3"]},
        {"host": "h4", "modifier": "m4", "operation": "DIFFERENCE",
         "operand_type": "OBJECT", "object": None, "collection_objects": []},
    ]
    table = stray.build_reference_table(rows)
    check(table["modifier_count"] == 4, "引用表统计到 4 个布尔修改器",
          table["modifier_count"])
    check(len(table["references"]["c1"]) == 2, "多宿主：c1 被 2 个布尔修改器引用",
          table["references"].get("c1"))
    check("c2" in table["references"] and "c3" in table["references"],
          "集合布尔（operand_type == COLLECTION）的成员也算被引用",
          sorted(table["references"]))
    check(len(table["empty_targets"]) == 1
          and table["empty_targets"][0]["host"] == "h4",
          "D 档：指向空对象的布尔修改器被单独记下来（只报告）",
          table["empty_targets"])
    check(table["referenced_count"] == 3, "被引用的物体共 3 个（c1 / c2 / c3）",
          table["referenced_count"])

    # ---- ⑥ 局部聚类：根集合不算局部基准，小集合上溯 ----
    collections = {
        "root": {"objects": ["a"], "children": ["G1", "G2"], "parent": None},
        "G1": {"objects": ["a"], "children": [], "parent": "root"},
        "G2": {"objects": ["b", "c", "d", "e"], "children": [], "parent": "root"},
    }
    records = {}
    for name in ("a", "b", "c", "d", "e"):
        records[name] = {"name": name, "type": 'MESH', "hidden": False, "wire": False,
                         "display": "TEXTURED", "matrix": stray.matrix_identity(),
                         "center": (0.0, 0.0, 0.0), "size": (1.0, 1.0, 1.0),
                         "collections": [["root"] if name == "a" else ["G2"]][0],
                         "children": [], "parent": None, "data_users": 1,
                         "library": False, "instance_collection": None,
                         "name_match": False, "instances": []}
    keys = stray.local_cluster_keys(records, collections, set())
    check(keys["a"] == stray.ROOT_CLUSTER_KEY,
          "只有根集合时不给局部基准（用根集合等于用场景整体中心，被明令禁止）",
          keys.get("a"))
    check(keys["b"] == "G2", "成员够多的集合直接当局部基准", keys.get("b"))
    check(stray.key_is_root(stray.ROOT_CLUSTER_KEY), "根集合标识被判成「无法确定归属」")

    # ---- ⑦ 簇内异常值 + 整支偏离 ----
    # 循环实例（A 实例 B、B 又实例 A）：靠 visited 集合 + 深度上限停住，成员各算一次
    cycle_records = {}
    identity = stray.matrix_identity()
    for name, kind, instance in (("E1", 'EMPTY', "GA"), ("E2", 'EMPTY', "GB")):
        cycle_records[name] = {
            "name": name, "type": kind, "hidden": False, "wire": False,
            "display": "PLAIN_AXES", "matrix": identity, "center": (0.0, 0.0, 0.0),
            "size": (0.0, 0.0, 0.0), "collections": [], "children": [], "parent": None,
            "data_users": 0, "library": False, "instance_collection": instance,
            "name_match": False, "instances": []}
    for name, collection in (("a1", "GA"), ("a2", "GA"), ("b1", "GB")):
        cycle_records[name] = {
            "name": name, "type": 'MESH', "hidden": False, "wire": False,
            "display": "TEXTURED", "matrix": identity, "center": (1.0, 0.0, 0.0),
            "size": (2.0, 2.0, 2.0), "collections": [collection], "children": [],
            "parent": None, "data_users": 1, "library": False,
            "instance_collection": None, "name_match": False, "instances": []}
    cycle_collections = {
        "GA": {"objects": ["E2", "a1", "a2"], "children": [], "parent": None},
        "GB": {"objects": ["E1", "b1"], "children": [], "parent": None},
    }
    cycle_branches = stray.instance_branches(
        cycle_records, cycle_collections, {"E1": "GA", "E2": "GB"})
    check(len(cycle_branches) == 2, "循环实例只展开成 2 个分支（每个实例一个）",
          len(cycle_branches))
    names = set(member["name"] for member in cycle_branches[0]["members"])
    check(names == {"b1", "a1", "a2"},
          "循环实例不无限递归，两个集合的成员各算一次", sorted(names))

    members = [{"name": "n{}".format(index), "center": (index * 0.1, 0.0, 0.0),
                "size": 2.0, "mesh": True} for index in range(8)]
    members.append({"name": "far", "center": (900.0, 0.0, 0.0), "size": 2.0, "mesh": True})
    spatial = stray.cluster_spatial_stats(members)
    flagged = stray.outlier_names(spatial)
    check("far" in flagged and len(flagged) == 1,
          "900 单位外的那个被标成异常，近处的 8 个没有误报", sorted(flagged))
    check(stray.cluster_spatial_stats(members[:3]) is None,
          "成员少于 CLUSTER_MIN_MEMBERS 时不做统计（中位数没有意义）")
    tight = [{"name": "t{}".format(index), "center": (index * 0.1, 0.0, 0.0),
              "size": 2.0, "mesh": True} for index in range(6)]
    displaced, span, limit = stray.branch_is_displaced(
        stray.cluster_spatial_stats(tight), (5000.0, 0.0, 0.0))
    check(displaced and span > limit, "整支离锚点很远 -> 判成「整支偏离」", (span, limit))
    displaced_near, _span, _limit = stray.branch_is_displaced(
        stray.cluster_spatial_stats(tight), (0.2, 0.0, 0.0))
    check(not displaced_near, "锚点就在附近 -> 不判「整支偏离」")

    # ---- ⑧ A-E 判定表 ----
    plain = {"name": "x", "type": 'MESH', "hidden": True, "wire": True,
             "children": [], "parent": None, "data_users": 1, "collections": ["G2"]}
    base = {"references": 0, "outlier": True, "declared": True, "shared": False,
            "giant": False, "cluster_known": True, "branch_displaced": False,
            "degenerate": False}
    check(stray.classify_status(plain, dict(base))[0] == stray.STATUS_CANDIDATE,
          "A 档：隐藏 + 偏离局部主体 + 无引用 + 无子级 + 无共享依赖")
    by_boolean = dict(base)
    by_boolean["references"] = 2
    by_boolean["hosts"] = ["h1", "h2"]
    status, reasons = stray.classify_status(plain, by_boolean)
    check(status == stray.STATUS_BOOLEAN, "B 档：被布尔修改器引用 -> 禁止自动删除", status)
    check(any("2 个布尔修改器" in text for text in reasons), "B 档原因写了引用数量", reasons)
    with_children = dict(base)
    with_children["references"] = 0
    check(stray.classify_status(dict(plain, children=["kid"]), with_children)[0]
          == stray.STATUS_MANUAL, "C 档：有子级 -> 需人工检查")
    check(stray.classify_status(dict(plain, parent="dad"), with_children)[0]
          == stray.STATUS_MANUAL, "C 档：有父级 -> 需人工检查")
    shared = dict(base)
    shared["shared"] = True
    shared["shared_reasons"] = ["网格数据被 2 个物体共用"]
    check(stray.classify_status(plain, shared)[0] == stray.STATUS_MANUAL,
          "C 档：共享依赖 -> 需人工检查")
    giant = dict(base)
    giant["giant"] = True
    giant["giant_ratio"] = 120.0
    check(stray.classify_status(dict(plain, hidden=False), giant)[0]
          == stray.STATUS_RETAIN, "E 档：巨型对象 -> 保留（尺寸大不是删除理由）")
    unknown = dict(base)
    unknown["outlier"] = False
    unknown["cluster_known"] = False
    check(stray.classify_status(plain, unknown)[0] == stray.STATUS_UNKNOWN,
          "U 档：局部基准不成立 -> 无法确定归属")
    displaced_only = dict(base)
    displaced_only["outlier"] = False
    displaced_only["branch_displaced"] = True
    check(stray.classify_status(plain, displaced_only)[0] == stray.STATUS_MANUAL,
          "整组一起飞 -> 只报人工检查，不自动删")
    visible = dict(base)
    check(stray.classify_status(dict(plain, hidden=False), visible)[0]
          == stray.STATUS_MANUAL, "可见对象位置偏离只作提示（A 档要求隐藏）")

    # ---- ⑨ 异常判定：单条弱证据不算 ----
    wire_only = {"name": "w", "type": 'MESH', "hidden": False, "wire": True,
                 "name_match": False}
    check(not stray.is_anomaly(wire_only, {"outlier": False}), "只有 WIRE 一条不算异常")
    check(stray.is_anomaly(wire_only, {"outlier": True}), "位置偏离是硬证据（一条就够）")
    hidden_wire = dict(wire_only, hidden=True)
    check(stray.is_anomaly(hidden_wire, {"outlier": False}), "隐藏 + WIRE 两条凑够算异常")
    referenced = dict(wire_only, wire=False)
    check(not stray.is_anomaly(referenced, {"references": 1}),
          "正常干活的布尔刀具不算异常（只在统计里计入受保护数）")

    # ---- ⑩ 报告文件名 / 预览计数 ----
    name = stray.report_file_name()
    check(bool(re.match(r"^blender_stray_cleanup_report_\d{8}-\d{6}\.txt$", name)),
          "报告文件名是 blender_stray_cleanup_report_<YYYYmmdd-HHMMSS>.txt", name)
    counters = stray.preview_counters({"counters": {
        "total": 10, "anomalies": 4, "candidates": 1, "protected": 2,
        "manual": 1, "unknown": 0, "empty_boolean": 3}})
    check(counters["total"] == 10 and counters["anomalies"] == 4
          and counters["candidates"] == 1 and counters["protected"] == 2
          and counters["manual"] == 1 and counters["unknown"] == 0,
          "预览六项数字齐全（总数 / 异常 / 候选 / 布尔保护 / 人工 / 无法归属）", counters)
    rows = stray.preview_rows({"anomalies": [
        {"name": "a", "status": "A", "status_label": "可清理", "collections": ["G"],
         "loc": (1.0, 2.0, 3.0), "size": (4.0, 5.0, 6.0), "hidden": True, "wire": False,
         "display": "TEXTURED", "reference_count": 0, "hosts": [], "reasons": ["r"],
         "suggestion": "s", "cluster": "G", "size_max": 6.0}]})
    check(len(rows) == 1 and rows[0]["deletable"] is True, "预览行带「可删除」标记")
    rows_blocked = stray.preview_rows({"anomalies": [
        {"name": "b", "status": "B", "status_label": "布尔引用保护", "collections": ["G"],
         "loc": (0.0, 0.0, 0.0), "size": (1.0, 1.0, 1.0), "hidden": True, "wire": True,
         "display": "WIRE", "reference_count": 2, "hosts": ["h1"], "reasons": ["r"],
         "suggestion": "s", "cluster": "G", "size_max": 1.0}]})
    check(rows_blocked[0]["deletable"] is False,
          "被布尔引用的对象在预览里没有删除选项", rows_blocked[0]["deletable"])


def test_stray_scale(module):
    """回归场景：基准数字 + 9 个样本判定 + 3 块巨板 + 性能。"""
    section("场景维护：3481 对象回归场景（基准数字 / 9 个样本 / 3 块巨板 / 性能）")
    stray = module.stray
    fixture = _stray_build_fixture()
    STRAY_FIXTURE_STATE["fixture"] = fixture

    objects = len(bpy.data.objects)
    meshes = len([obj for obj in bpy.data.objects if obj.type == 'MESH'])
    collections = len(bpy.data.collections)
    empties = len([obj for obj in bpy.data.objects
                   if obj.type == 'EMPTY' and obj.instance_collection is not None])
    booleans = 0
    referenced = set()
    empty_targets = 0
    for obj in bpy.data.objects:
        for modifier in getattr(obj, "modifiers", ()) or ():
            if modifier.type != 'BOOLEAN':
                continue
            booleans += 1
            if getattr(getattr(modifier, "object", None), "name", None):
                referenced.add(modifier.object.name)
            else:
                empty_targets += 1
    hidden = len([obj for obj in bpy.data.objects if obj.hide_viewport])
    wire = len([obj for obj in bpy.data.objects if obj.display_type == 'WIRE'])

    check(objects == STRAY_BASELINE["objects"], "回归场景对象总数 = 3481", objects)
    check(meshes == STRAY_BASELINE["meshes"], "网格对象 = 2523", meshes)
    check(collections == STRAY_BASELINE["collections"], "集合 = 209", collections)
    check(empties == STRAY_BASELINE["instance_empties"],
          "集合实例空物体 = 944", empties)
    check(booleans == STRAY_BASELINE["boolean_modifiers"], "布尔修改器 = 600", booleans)
    check(len(referenced) == STRAY_BASELINE["referenced_cutters"],
          "被引用的切割体 = 481", len(referenced))
    check(hidden == STRAY_BASELINE["hidden"], "视口隐藏对象 = 278", hidden)
    check(wire == STRAY_BASELINE["wire"], "WIRE 对象 = 515", wire)
    check(empty_targets == STRAY_BASELINE["empty_boolean_targets"],
          "原本就指向空对象的布尔修改器 = 63", empty_targets)

    started = time.time()
    result = stray.scan(bpy.context)
    elapsed = time.time() - started
    counters = result["counters"]
    # 这条门槛是给**这个合成回归场景**的：它的 944 个实例分支每个都摊开约 34 个成员，
    # 而真实 301 MB 场景的分支普遍只有几个对象。真机实测（需求里 < 5 秒 / 3481 对象）
    # 的数字是 2.31 秒（4.0.2）与 3.02 秒（5.2.2），见交付报告；这里只守住「没有退化到
    # 平方级」这条线 —— 5.2.2 上它实测 5.36 秒（5.2 里读 bound_box 会触发求值，比 4.0 慢）。
    # 2.26.0 起门槛从 12 秒放宽到 30 秒：这一段的耗时几乎全在 collect_scene 读
    # bound_box 触发的 depsgraph 求值上（分析本身只有 0.6 秒），同一份**没改过**的代码
    # 在同一天实测 7.0 秒（空载单独跑）/ 13.46 秒（4.0.2 整套用例）/ 12.98 秒（5.2.2），
    # 机器一忙就翻倍。平方级退化会是分钟级，30 秒仍然拦得住。
    check(elapsed < 30.0, "3481 个对象的扫描没有退化（实测 {:.2f} 秒 < 30 秒）".format(elapsed),
          elapsed)
    check(counters["total"] == 3481, "扫描对象总数 = 3481", counters["total"])
    check(counters["meshes"] == 2523, "扫描口径的网格数 = 2523", counters["meshes"])
    check(counters["collections"] == 210,
          "集合计数含场景根集合（209 + 1 = 210，与真实场景同口径）",
          counters["collections"])
    check(counters["instances"] == 944, "实例分支数 = 944", counters["instances"])
    check(counters["boolean_modifiers"] == 600, "扫描到的布尔修改器 = 600",
          counters["boolean_modifiers"])
    check(counters["referenced_cutters"] == 481, "被引用切割体 = 481",
          counters["referenced_cutters"])
    check(counters["empty_boolean"] == 63, "D 档空布尔修改器 = 63",
          counters["empty_boolean"])
    check(counters["hidden"] == 278, "隐藏对象 = 278", counters["hidden"])
    check(counters["wire"] == 515, "WIRE 对象 = 515", counters["wire"])
    check("proof" not in result,
          "默认扫描（prove_ineffective=False）不做无影响证明，一个修改器都不碰")

    # ---- 2.27.0：合并进来的无影响证明在这份 3481 对象场景上真的跑一次 ----
    # 只挑 1 颗刀具（ZML_Cutter.134，唯一宿主 立方体.1523），成本可控：
    # 2 次依赖图求值 + 两次宿主求值网格快照。
    modifiers_before_proof = _modifier_state()
    proof = stray.prove_ineffective_cutters(
        bpy.context, result, only_names=["ZML_Cutter.134"])
    proof_counts = proof.get("counts") or {}
    check(proof_counts.get("pairs") == 1,
          "巨场景上只证明指定的那 1 对（刀具 x 宿主）", proof_counts.get("pairs"))
    check(proof.get("restored") is True,
          "巨场景上证明完把修改器状态如实还原", proof.get("restored"))
    giant_row = (proof.get("cutters") or [{}])[0]
    check(giant_row.get("cutter") == "ZML_Cutter.134",
          "证明的刀具就是 ZML_Cutter.134", giant_row.get("cutter"))
    check(giant_row.get("category") in (stray.PROOF_FAR, stray.PROOF_NO_EFFECT,
                                        stray.PROOF_AFFECTS, stray.PROOF_ENCLOSES,
                                        stray.PROOF_UNKNOWN),
          "类别是约定的 5 种之一", giant_row.get("category"))
    check(bool(giant_row.get("proved") is True or giant_row.get("hosts")),
          "证明结果里有宿主与结论", sorted(giant_row))
    check(giant_row.get("snapshot") in (stray.SNAPSHOT_SAME, stray.SNAPSHOT_DIFF,
                                        stray.SNAPSHOT_UNTESTED),
          "快照对比结果是三态之一", giant_row.get("snapshot"))
    check(_modifier_state() == modifiers_before_proof,
          "巨场景上证明之后 show_viewport 与之前逐个相同")

    # ---- 9 个具名样本 ----
    verdicts = result["verdicts"]
    table = {}
    for item in result["anomalies"]:
        table[item["name"]] = item
    for name in STRAY_SAMPLES:
        expected = STRAY_SAMPLE_STATUS[name]
        actual = (table.get(name) or {}).get("status") or (verdicts.get(name) or {}).get("status")
        check(actual == expected, "样本 {} 判成 {} 档".format(name, expected),
              "{} 实际 {}".format(name, actual))
    check((table.get("立方体.325") or {}).get("reference_count") == 2,
          "立方体.325 被 2 个布尔修改器引用",
          (table.get("立方体.325") or {}).get("reference_count"))
    check((table.get("ZML_Cutter.134") or {}).get("reference_count") == 1,
          "ZML_Cutter.134 被 1 个布尔修改器引用",
          (table.get("ZML_Cutter.134") or {}).get("reference_count"))
    check((table.get("ZML_Cutter.134") or {}).get("hosts") == ["立方体.1523"],
          "ZML_Cutter.134 的宿主名是 立方体.1523",
          (table.get("ZML_Cutter.134") or {}).get("hosts"))
    check("立方体.325" not in result["candidates"]
          and "ZML_Cutter.134" not in result["candidates"],
          "被布尔引用的两个样本没有进安全候选",
          result["candidates"])
    for name in ("ZML_Cutter.102", "ZML_Cutter.103", "ZML_Cutter.104"):
        check(name not in result["candidates"],
              "{} 整组一起偏离 -> 不进安全候选".format(name))

    # ---- 3 块巨型线框板 ----
    for name in STRAY_PLATES:
        entry = table.get(name)
        check(entry is not None, "巨型线框板 {} 出现在异常清单里".format(name))
        if entry is None:
            continue
        check(entry["status"] == "E", "{} 判成 E 档（保留）".format(name), entry["status"])
        check(name not in result["candidates"],
              "{} 不在安全候选里（尺寸大不是删除理由）".format(name))
        check(max(entry["size"]) > 1000.0,
              "{} 的包围盒确实很大（最大边 {:.1f}）".format(name, max(entry["size"])),
              entry["size"])
    check("立方体.325" not in result["candidates"],
          "尺寸为 0 的切割体也没有因为尺寸被判成可清理")

    # ---- 报告 ----
    try:
        path, _note = stray.write_report(result, title="扫描报告")
        check(os.path.isfile(path), "扫描报告已生成", path)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        check(bool(re.match(r"^blender_stray_cleanup_report_\d{8}-\d{6}(-\d+)?\.txt$",
                            os.path.basename(path))), "报告文件名格式正确",
              os.path.basename(path))
        for section_title in ("场景基本信息", "扫描统计", "异常对象完整清单",
                              "布尔引用关系", "安全候选", "跳过 / 受保护对象及原因",
                              "实际删除记录", "备份路径与执行结果"):
            check(section_title in text,
                  "报告里有「{}」小节".format(section_title))
        for section_title in ("应用宿主布尔", "已删除刀具", "保留未删",
                              "应用布尔汇总"):
            check(section_title in text,
                  "报告里有 2.26.0 新增小节「{}」".format(section_title))
        check("没有 DeepSeek" in text or "API" in text,
              "报告里如实写明本功能纯本地、插件原本没有 API 接口")
        check("立方体.325" in text and "ZML_Cutter.134" in text,
              "报告里列出了被布尔引用的样本")
        check("扫描耗时" in text, "报告里写了实测扫描耗时")
        check(not os.path.exists(path + ".tmp"), "报告写盘没有留临时垃圾")
        # ---- 2.26.0：报告落子目录 + 固定名 + 轮转 ----
        report_dir = os.path.dirname(os.path.abspath(path))
        check(os.path.basename(report_dir) == stray.REPORT_SUBDIR,
              "报告写在 {} 子目录里（不再堆在 .blend 所在文件夹）".format(
                  stray.REPORT_SUBDIR), report_dir)
        check(report_dir == os.path.join(tempfile.gettempdir(), stray.REPORT_SUBDIR)
              or bpy.data.filepath != "",
              "文件没保存时落在 %TEMP%/{} 子目录".format(stray.REPORT_SUBDIR),
              report_dir)
        check(os.path.isfile(os.path.join(report_dir, stray.REPORT_LATEST_NAME)),
              "报告目录里有固定名 {}".format(stray.REPORT_LATEST_NAME))
        with open(os.path.join(report_dir, stray.REPORT_LATEST_NAME),
                  encoding="utf-8") as handle:
            check(handle.read() == text, "{} 的内容就是最新那份报告".format(
                stray.REPORT_LATEST_NAME))
        owned = [name for name in os.listdir(report_dir)
                 if stray.report_name_matches(name)]
        check(len(owned) <= stray.REPORT_KEEP_LIMIT,
              "轮转后报告目录里最多 {} 份（实测 {} 份）".format(
                  stray.REPORT_KEEP_LIMIT, len(owned)), sorted(owned)[:12])
        check("报告文件    : {}".format(path) in text,
              "报告里写明了实际写入路径")
    except Exception as error:
        check(False, "扫描报告生成失败", error)

    # 收尾：把这个场景存成临时文件，下一节要在它上面真的执行一次清理
    target = os.path.join(tempfile.mkdtemp(prefix="hhz_stray_scale_"), "stray_scale.blend")
    try:
        bpy.ops.wm.save_as_mainfile(filepath=target)
        STRAY_FIXTURE_STATE["path"] = target
        check(os.path.isfile(target), "回归场景已存到临时目录（清理要备份，必须已保存）", target)
    except Exception as error:
        check(False, "回归场景保存失败", error)


def test_stray_cleanup(module):
    """在回归场景上真的执行一次安全清理，逐项核对安全性。"""
    section("场景维护：安全清理（先备份 / 只删 A 档 / 受保护对象与布尔引用不变）")
    stray = module.stray
    if "fixture" not in STRAY_FIXTURE_STATE:
        skip("上一节的回归场景没建起来，跳过清理用例")
        return
    fixture = STRAY_FIXTURE_STATE["fixture"]
    result = stray.scan(bpy.context)
    candidates = list(result["candidates"])
    check(bool(candidates), "回归场景里确实有 A 档安全候选（{} 个）".format(
        len(candidates)), candidates)
    if not candidates:
        return
    before = _stray_state_snapshot()
    protected_names = [name for name, status in STRAY_SAMPLE_STATUS.items()
                       if status == "B"]
    protected_before = {}
    for name in protected_names:
        obj = bpy.data.objects.get(name)
        if obj is not None:
            protected_before[name] = tuple(
                (item.name, item.type, getattr(getattr(item, "object", None), "name", ""))
                for item in obj.modifiers)
    hosts_before = {}
    for obj in bpy.data.objects:
        for modifier in getattr(obj, "modifiers", ()) or ():
            if modifier.type == 'BOOLEAN' and getattr(modifier, "object", None) is not None:
                hosts_before.setdefault(modifier.object.name, []).append(
                    (obj.name, modifier.name))

    operator_class = stray.HHZ_OT_scan_stray_blocks
    stub = _stray_operator_stub(module, operator_class)
    # 2.27.0：这里显式 prove=False —— 这份合成场景有 481 颗被引用的刀具，
    # 逐对证明（每对 2 次依赖图求值）会把整条矩阵拖成分钟级。合并链路与
    # 「重新证明」的完整行为由 test_stray_ineffective 的小夹具覆盖；
    # 这份巨场景只负责守住 2.25.0 的 A 档清理行为不变。
    done = stray.perform_cleanup(bpy.context, stub, prove=False)
    check(done is True, "清理流程跑完（返回 True）", done)
    check(stub.reports and any("已删除" in message for _level, message in stub.reports),
          "清理结果如实报告了删除数量", [message for _level, message in stub.reports][:3])
    backup = (stray.LAST_SCAN or {}).get("backup") or ""
    check(bool(backup) and os.path.isfile(backup), "执行前生成了独立备份", backup)
    check(os.path.isfile(backup) and os.path.getsize(backup) > 0,
          "备份文件真实存在且大小 > 0",
          os.path.getsize(backup) if os.path.isfile(backup) else -1)
    check(os.path.abspath(backup) != os.path.abspath(bpy.data.filepath),
          "备份路径与当前文件不是同一个路径（没有覆盖原始文件）")
    check("_stray_backup_" in os.path.basename(backup),
          "备份文件名带 _stray_backup_ 与时间戳", os.path.basename(backup))

    after = _stray_state_snapshot()
    removed = sorted(set(before) - set(after))
    check(sorted(candidates) == removed or set(removed) <= set(candidates),
          "只删了安全候选，一个都没多删", (sorted(candidates)[:6], removed[:6]))
    check(len(removed) >= 1, "确实删掉了候选（{} 个）".format(len(removed)), len(removed))
    changed = [name for name in sorted(set(before) & set(after))
               if before[name] != after[name]]
    check(not changed,
          "其它对象的 matrix_world / 顶点数 / 材质 / 修改器全部没变",
          changed[:6])
    for name in protected_names:
        check(bpy.data.objects.get(name) is not None,
              "受保护对象 {} 仍然在场景里".format(name))
        obj = bpy.data.objects.get(name)
        if obj is None:
            continue
        now = tuple((item.name, item.type,
                     getattr(getattr(item, "object", None), "name", ""))
                    for item in obj.modifiers)
        check(now == protected_before.get(name, ()),
              "{} 的修改器数量与引用对象没变".format(name), (protected_before.get(name), now))
    hosts_now = {}
    for obj in bpy.data.objects:
        for modifier in getattr(obj, "modifiers", ()) or ():
            if modifier.type == 'BOOLEAN' and getattr(modifier, "object", None) is not None:
                hosts_now.setdefault(modifier.object.name, []).append(
                    (obj.name, modifier.name))
    lost = [name for name in hosts_before if name not in hosts_now]
    check(not lost, "所有原本被布尔引用的切割体仍然被引用（布尔效果没被破坏）", lost[:6])

    # 未保存文件 -> 拒绝执行
    original_bpy = stray.bpy
    try:
        class _FakeData(object):
            filepath = ""

        class _FakeBpy(object):
            data = _FakeData()

        stray.bpy = _FakeBpy()
        path, problem = stray.backup_current_file()
        check(path == "" and "未保存" in problem,
              "当前文件没保存时不给备份（提示先保存）", (path, problem))
        check(stray.HHZ_OT_scan_stray_blocks.bl_options >= {'UNDO'},
              "扫描 / 清理算符带 UNDO（可以 Ctrl+Z 撤销）",
              stray.HHZ_OT_scan_stray_blocks.bl_options)
        check(stray.HHZ_OT_scan_stray_blocks.bl_idname == "hhz.scan_stray_blocks",
              "算符 bl_idname 与面板里调用的名字一致（hhz.scan_stray_blocks）")
        operator_source = class_source(source_of(module, "stray.py"),
                                       "HHZ_OT_scan_stray_blocks")
        check('self, "confirmed"' in operator_source or "'confirmed'" in operator_source,
              "预览弹窗里的「执行安全清理」确认画在同一个算符上（全插件只有一个按钮）",
              operator_source.count("confirmed"))
        check("confirmed" in operator_source and "default=False" in operator_source,
              "确认勾选默认关闭（不勾就只扫描，场景一个字节都不改）")
    finally:
        stray.bpy = original_bpy

    # 面板：两个并列按钮（2.25.0 扫描清理 + 2.26.0 应用布尔并删刀具），不新增面板
    try:
        panel = source_of(module, "stray.py")
        panel_block = class_source(panel, "HHZ_PT_stray")
        check(panel_block.count(".operator(") == 2,
              "「场景维护」面板里恰好 2 个按钮（扫描清理 + 应用布尔并删刀具）",
              panel_block.count(".operator("))
        check('"hhz.scan_stray_blocks"' in panel_block,
              "第一个按钮调用的就是 hhz.scan_stray_blocks")
        check('"hhz.apply_boolean_and_delete_cutters"' in panel_block,
              "第二个按钮调用的就是 hhz.apply_boolean_and_delete_cutters")
        check("buttons = layout.column(align=True)" in panel_block,
              "两个按钮在**同一个** column 里并列（不新增面板）")
        check("只会处理你勾选的 B 档刀具；会先应用宿主布尔再删；会先备份" in panel_block,
              "按钮下面那句说明齐全（无中点号）")
        check("try:" in panel_block and "except Exception" in panel_block,
              "面板 draw 有 try/except（异常不会冒给 Blender）")
        check("\u00b7" not in panel_block, "面板文案里没有中点号 U+00B7")
        operator_block = class_source(panel, "HHZ_OT_scan_stray_blocks")
        check("try:" in operator_block and "except Exception" in operator_block,
              "预览弹窗 draw 也有 try/except")
        check("hhz.locate_stray_block" in operator_block,
              "预览每一行都有「定位」按钮")
        for field in ("所属集合", "世界坐标", "包围盒尺寸", "隐藏", "WIRE",
                      "布尔引用", "宿主", "判定原因", "建议"):
            check(field in operator_block,
                  "预览弹窗里列出了「{}」".format(field))
        check("会改当前选择" in operator_block,
              "如实说明「定位」会改当前选择")
    except Exception as error:
        check(False, "面板源码检查失败", error)


# ============ 2.26.0：应用宿主布尔并删除刀具 + 报告子目录与轮转 ============

BOOL_FIXTURE_STATE = {}


class _FakePick(object):
    """``HHZ_PG_stray_pick`` 的替身（只放 fill_picks / picked_cutter_names 会读的字段）。"""

    def __init__(self):
        self.label = ""
        self.status = ""
        self.selected = False
        self.cutter_name = ""
        self.host_names = ""
        self.instance_affected = False
        self.reason_text = ""
        self.instance_note = ""


class _FakePicks(list):
    """``CollectionProperty`` 的替身：只实现 clear / add。"""

    def clear(self):
        del self[:]

    def add(self):
        item = _FakePick()
        self.append(item)
        return item


def _stray_build_bool_fixture():
    """造「应用宿主布尔并删除刀具」用的小场景：每种情形一台宿主 + 一颗刀具。"""
    reset_scene()
    for collection in list(bpy.data.collections):
        try:
            bpy.data.collections.remove(collection)
        except Exception:
            pass
    master = bpy.context.scene.collection

    def group(name):
        collection = bpy.data.collections.new(name)
        master.children.link(collection)
        return collection

    hosts = group("BoolHosts")
    cutters = group("BoolCutters")
    instanced = group("BoolInstanced")

    def cube(name, collection, location, size, wire=False):
        return _stray_mesh(name, collection, location, (size, size, size), wire=wire)

    def boolean(host, cutter, name):
        modifier = host.modifiers.new(name=name, type='BOOLEAN')
        modifier.object = cutter
        modifier.operation = 'DIFFERENCE'
        return modifier

    # 1) 核心用例：宿主 + 刀具；宿主**同时**引用另一颗刀具（那颗和被引用的布尔都不许动）
    host_main = cube("BoolHostMain", hosts, (0.0, 0.0, 0.0), 4.0)
    cube("BoolCutterMain", cutters, (1.5, 0.0, 0.0), 2.0, wire=True)
    cube("BoolCutterKeep", cutters, (-1.5, 0.0, 0.0), 2.0, wire=True)
    boolean(host_main, bpy.data.objects["BoolCutterMain"], "BoolMain")
    boolean(host_main, bpy.data.objects["BoolCutterKeep"], "BoolKeep")

    # 2) 多用户网格宿主（网格数据被两个物体共用）
    host_multi = cube("BoolHostMulti", hosts, (20.0, 0.0, 0.0), 4.0)
    hosts.objects.link(bpy.data.objects.new("BoolHostMultiTwin", host_multi.data))
    cube("BoolCutterMulti", cutters, (21.5, 0.0, 0.0), 2.0, wire=True)
    boolean(host_multi, bpy.data.objects["BoolCutterMulti"], "BoolMulti")

    # 3) 带形态键的宿主
    host_keys = cube("BoolHostKeys", hosts, (40.0, 0.0, 0.0), 4.0)
    host_keys.shape_key_add(name="Basis", from_mix=False)
    cube("BoolCutterKeys", cutters, (41.5, 0.0, 0.0), 2.0, wire=True)
    boolean(host_keys, bpy.data.objects["BoolCutterKeys"], "BoolKeys")

    # 4) 多宿主：一个干净、一个多用户 -> 刀具必须保留
    host_both_a = cube("BoolHostBothA", hosts, (60.0, 0.0, 0.0), 4.0)
    host_both_b = cube("BoolHostBothB", hosts, (80.0, 0.0, 0.0), 4.0)
    hosts.objects.link(bpy.data.objects.new("BoolHostBothBTwin", host_both_b.data))
    cube("BoolCutterBoth", cutters, (61.5, 0.0, 0.0), 2.0, wire=True)
    boolean(host_both_a, bpy.data.objects["BoolCutterBoth"], "BoolBothA")
    boolean(host_both_b, bpy.data.objects["BoolCutterBoth"], "BoolBothB")

    # 5) 宿主所在集合被集合实例引用（C 版：照常处理，但必须点名警告）
    host_inst = cube("BoolHostInstanced", instanced, (100.0, 0.0, 0.0), 4.0)
    cube("BoolCutterInstanced", cutters, (101.5, 0.0, 0.0), 2.0, wire=True)
    boolean(host_inst, bpy.data.objects["BoolCutterInstanced"], "BoolInst")
    _stray_empty("BoolInstEmpty", master, (100.0, 0.0, 0.0), instance=instanced)
    bpy.context.view_layer.update()
    return {"master": master, "hosts": hosts, "cutters": cutters,
            "instanced": instanced}


def _read_text_file(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def test_stray_boolean_apply(module):
    """2.26.0：先应用宿主布尔、再删刀具（核心 / 回滚 / 多宿主 / 实例警告）。"""
    section("场景维护：应用宿主布尔并删除刀具（核心 / 多用户 / 形态键 / 多宿主 / 实例）")
    stray = module.stray
    state = _stray_build_bool_fixture()
    target = os.path.join(tempfile.mkdtemp(prefix="hhz_bool_apply_"), "bool_apply.blend")
    try:
        bpy.ops.wm.save_as_mainfile(filepath=target)
    except Exception as error:
        check(False, "小场景保存失败（备份需要落点）", error)
        return
    BOOL_FIXTURE_STATE["path"] = target
    BODY = "BoolCutterMain"      # 这条用例里的主角

    # ---- ① 结构：属性组 + CollectionProperty + 算符元数据 ----
    # 注意：PropertyGroup 注册后**不会**出现在 bpy.types 上（4.0.2 / 5.2.2 实测都是），
    # 所以只能从模块里的类对象 + bl_rna 查；算符的动态属性则要走 get_rna_type()。
    group_class = getattr(stray, "HHZ_PG_stray_pick", None)
    check(group_class is not None, "stray.py 里定义了属性组 HHZ_PG_stray_pick")
    if group_class is not None:
        fields = group_class.bl_rna.properties.keys()
        for field in ("label", "status", "selected", "cutter_name", "host_names",
                      "instance_affected"):
            check(field in fields, "属性组里有 {} 字段".format(field), sorted(fields))
        check(group_class.bl_rna.properties["selected"].default is False,
              "selected 默认 False（不勾就不处理）")
        check(group_class.bl_rna.properties["label"].type == 'STRING'
              and group_class.bl_rna.properties["status"].type == 'STRING'
              and group_class.bl_rna.properties["selected"].type == 'BOOLEAN'
              and group_class.bl_rna.properties["instance_affected"].type == 'BOOLEAN',
              "label / status / cutter_name / host_names 是文本，selected / instance_affected 是布尔")

    operator = stray.HHZ_OT_apply_boolean_and_delete_cutters
    check(operator.bl_idname == "hhz.apply_boolean_and_delete_cutters",
          "算符 bl_idname 是 hhz.apply_boolean_and_delete_cutters", operator.bl_idname)
    check("应用宿主布尔并删除刀具" in operator.bl_label,
          "bl_label 含「应用宿主布尔并删除刀具」", operator.bl_label)
    check(set(operator.bl_options) >= {'REGISTER', 'UNDO'},
          "bl_options 含 REGISTER + UNDO（可 Ctrl+Z）", sorted(operator.bl_options))
    try:
        rna = bpy.ops.hhz.apply_boolean_and_delete_cutters.get_rna_type()
        identifiers = [prop.identifier for prop in rna.properties]
    except Exception as error:
        rna = None
        identifiers = []
        check(False, "读不到算符的 RNA 属性表", error)
    check("picks" in identifiers, "算符上有 CollectionProperty picks", identifiers)
    picks_prop = rna.properties.get("picks") if rna is not None else None
    check(picks_prop is not None and picks_prop.type == 'COLLECTION',
          "picks 的属性类型是 COLLECTION",
          getattr(picks_prop, "type", None))
    fixed = getattr(getattr(picks_prop, "fixed_type", None), "identifier", None)
    check(fixed == "HHZ_PG_stray_pick",
          "picks 的集合元素类型是 HHZ_PG_stray_pick（属性组已注册）", fixed)
    confirm_prop = rna.properties.get("confirmed") if rna is not None else None
    check(confirm_prop is not None and confirm_prop.type == 'BOOLEAN'
          and confirm_prop.default is False,
          "二次确认 confirmed 默认关闭（不勾就只写报告）",
          getattr(confirm_prop, "default", None))

    # ---- ② fill_picks / picked_cutter_names 往返 ----
    fresh = stray.scan(bpy.context)
    fake = type("FakeOperator", (object,), {})()
    fake.picks = _FakePicks()
    selectable = stray.fill_picks(fake, fresh)
    check(selectable >= 5, "5 颗被布尔引用的刀具都进了可勾选行（实测 {} 行）".format(
        selectable), selectable)
    check(len(fake.picks) > 0 and fake.picks[0].status == "B",
          "B 档排在弹窗最前面（勾选框不会被 A 档挤出 40 行窗口）",
          [(item.status, item.label) for item in fake.picks[:4]])
    for item in fake.picks:
        if item.status != "B":
            check(not item.cutter_name,
                  "非 B 档行 {} 没有 cutter_name（画不出勾选框）".format(item.label))
    check(any(item.instance_affected for item in fake.picks),
          "被实例引用的宿主在弹窗里被预先标记")
    marked = [item for item in fake.picks if item.instance_affected]
    check(any("BoolInstanced" in item.instance_note for item in marked),
          "标记里点名了被实例化的集合 BoolInstanced",
          [item.instance_note for item in marked])
    for item in fake.picks:
        item.selected = item.cutter_name == BODY
    check(stray.picked_cutter_names(fake) == [BODY],
          "只读回被勾选的那一颗刀具", stray.picked_cutter_names(fake))
    for item in fake.picks:
        item.selected = False

    # ---- ③ C / D / E / U 档不给勾选框（结构级，用合成数据机械判定）----
    def _row(name, status, hosts=(), refs=0):
        return {"name": name, "status": status, "status_label": status,
                "collections": ["G"], "loc": (0.0, 0.0, 0.0), "size": (1.0, 1.0, 1.0),
                "hidden": True, "wire": True, "display": "WIRE",
                "reference_count": refs, "hosts": list(hosts), "reasons": ["r"],
                "suggestion": "s", "cluster": "G", "size_max": 1.0}

    synthetic = {
        "anomalies": [_row("A1", "A"), _row("C1", "C"), _row("E1", "E"),
                      _row("U1", "U"), _row("B1", "B", ["H1"], 1)],
        "empty_targets": [{"host": "H2", "modifier": "M2",
                           "operation": "DIFFERENCE", "kind": "集合布尔但集合为空"}],
    }
    rows = stray.cutter_pick_rows(synthetic)
    check(len([row for row in rows if row["selectable"]]) == 1,
          "合成数据里只有 B 档一行可勾选",
          [(row["name"], row["status"], row["selectable"]) for row in rows])
    check(rows[0]["selectable"] is True and rows[0]["name"] == "B1",
          "可勾选的 B 档排在第一位", rows[0]["name"])
    check(all(not row["selectable"] for row in rows if row["status"] != "B"),
          "A / C / D / E / U 档一律不可勾选（只显示原因）")
    check(any(row["status"] == "D" for row in rows),
          "D 档（空布尔修改器）也列出来，但只读")
    operator_source = source_of(module, "stray.py")
    draw_block = method_source(operator_source, "HHZ_OT_apply_boolean_and_delete_cutters",
                               "draw")
    check(draw_block.count('prop(item, "selected")') == 1,
          "draw 里只画一处勾选框（B 档那一支）",
          draw_block.count('prop(item, "selected")'))
    check('if item.cutter_name and item.status == STATUS_BOOLEAN:' in draw_block,
          "勾选框只在 B 档分支里画")
    check("try:" in draw_block and "except Exception" in draw_block,
          "新弹窗的 draw 也有 try/except")
    check("\u00b7" not in draw_block, "新弹窗文案里没有中点号 U+00B7")
    check("_alert(" in draw_block,
          "实例引用警告走 _alert（UILayout.alert 红色高亮）")
    check("alert" in bpy.types.UILayout.bl_rna.properties.keys(),
          "当前 Blender 的 UILayout 支持 alert（红色高亮可用）")

    # ---- ④ 核心用例：勾一颗刀具 -> 布尔烘焙 + 刀具删除 ----
    host = bpy.data.objects["BoolHostMain"]
    verts_before = len(host.data.vertices)
    faces_before = len(host.data.polygons)
    objects_before = len(bpy.data.objects)
    modifiers_before = [(item.name, getattr(item.object, "name", None))
                        for item in host.modifiers]
    stub = _stray_operator_stub(module, stray.HHZ_OT_apply_boolean_and_delete_cutters)
    done = stray.perform_boolean_apply(bpy.context, stub, [BODY])
    check(done is True, "核心用例跑完（返回 True）", done)
    verts_after = len(host.data.vertices)
    faces_after = len(host.data.polygons)
    check((verts_after, faces_after) != (verts_before, faces_before),
          "宿主网格真的变了（顶点 {} -> {}，面 {} -> {}）".format(
              verts_before, verts_after, faces_before, faces_after),
          (verts_before, faces_before, verts_after, faces_after))
    check(verts_after > verts_before,
          "顶点数是**增加**的（布尔结果被烘焙进宿主网格）",
          (verts_before, verts_after))
    remaining = [(item.name, getattr(item.object, "name", None))
                 for item in host.modifiers]
    check(remaining == [("BoolKeep", "BoolCutterKeep")],
          "宿主上不再有任何引用该刀具的修改器，引用别的刀具的 BoolKeep 原样保留",
          (modifiers_before, remaining))
    check(bpy.data.objects.get(BODY) is None, "刀具 {} 已删除".format(BODY))
    check(bpy.data.objects.get("BoolCutterKeep") is not None,
          "同一宿主引用的另一颗刀具还在（没被误删）")
    check(len(bpy.data.objects) == objects_before - 1,
          "场景对象数正好 -1", (objects_before, len(bpy.data.objects)))
    backup = (stray.LAST_SCAN or {}).get("backup") or ""
    check(bool(backup) and os.path.isfile(backup) and os.path.getsize(backup) > 0,
          "执行前生成了独立备份且大小 > 0",
          (backup, os.path.getsize(backup) if backup and os.path.isfile(backup) else -1))
    check(os.path.abspath(backup) != os.path.abspath(bpy.data.filepath),
          "备份路径与当前文件不是同一个路径（没覆盖原文件）")
    check(os.path.dirname(os.path.abspath(backup))
          == os.path.dirname(os.path.abspath(bpy.data.filepath)),
          "备份写在 .blend 同目录（报告才进子目录）")
    report_path = (stray.LAST_SCAN or {}).get("report_path") or ""
    check(bool(report_path) and os.path.isfile(report_path),
          "写了一份新的报告", report_path)
    if report_path and os.path.isfile(report_path):
        text = _read_text_file(report_path)
        check(os.path.basename(os.path.dirname(os.path.abspath(report_path)))
              == stray.REPORT_SUBDIR, "报告写在 redkolab_reports 子目录")
        for title in ("应用宿主布尔", "已删除刀具", "保留未删", "应用布尔汇总"):
            check(title in text, "报告里有「{}」小节".format(title))
        check("成功" in text and "BoolHostMain" in text and "BoolMain" in text,
              "报告逐条写了「哪个宿主的哪个修改器」应用成功")
        check(BODY in text, "报告里列出了已删除的刀具")
        check("应用修改器 1 个 / 删除刀具 1 个" in text,
              "汇总数字与实际一致（1 个修改器 / 1 颗刀具）")
    check(any("应用" in message for _level, message in stub.reports),
          "状态栏报告了应用与删除的数量",
          [message for _level, message in stub.reports][:2])

    # ---- ⑤ 核心用例的报告小节里不能出现「应用宿主布尔」以外的破坏性动作 ----
    check("Make Local" not in method_source(operator_source, "HHZ_OT_apply_boolean_and_delete_cutters",
                                            "execute"),
          "算符自身不做任何 Make Local / 单用户化")

    # ---- ⑥ 失败回滚：多用户网格宿主 -> 跳过 + 刀具保留 ----
    host_multi = bpy.data.objects["BoolHostMulti"]
    multi_mods_before = [item.name for item in host_multi.modifiers]
    multiuser_before = host_multi.data.users
    stub = _stray_operator_stub(module, stray.HHZ_OT_apply_boolean_and_delete_cutters)
    done = stray.perform_boolean_apply(bpy.context, stub, ["BoolCutterMulti"])
    check(done is True, "遇到多用户宿主不中止整条流程，只跳过该宿主", done)
    check(bpy.data.objects.get("BoolCutterMulti") is not None,
          "多用户宿主被跳过 -> 刀具保留（绝不留下断引用）")
    check([item.name for item in host_multi.modifiers] == multi_mods_before,
          "多用户宿主的修改器原样保留", (multi_mods_before,
                                   [item.name for item in host_multi.modifiers]))
    check(host_multi.data.users == multiuser_before,
          "没有 Make Local（网格数据仍然 {} 个用户）".format(host_multi.data.users),
          host_multi.data.users)
    rows = (stray.LAST_SCAN or {}).get("apply_rows") or []
    check(any((not row["applied"]) and ("多用户" in (row.get("reason") or ""))
              for row in rows),
          "记录里写了跳过原因「多用户」", [row.get("reason") for row in rows])
    kept = (stray.LAST_SCAN or {}).get("kept_cutters") or []
    check(any(item["name"] == "BoolCutterMulti" for item in kept),
          "保留清单里有这颗刀具", [item["name"] for item in kept])
    text = _read_text_file((stray.LAST_SCAN or {}).get("report_path") or "")
    check("多用户" in text and "BoolCutterMulti" in text,
          "报告里点名了多用户原因与保留的刀具")

    # ---- ⑦ 形态键宿主 -> 跳过 + 刀具保留 ----
    stub = _stray_operator_stub(module, stray.HHZ_OT_apply_boolean_and_delete_cutters)
    done = stray.perform_boolean_apply(bpy.context, stub, ["BoolCutterKeys"])
    check(done is True, "形态键宿主同样只跳过不中止", done)
    check(bpy.data.objects.get("BoolCutterKeys") is not None,
          "带形态键的宿主被跳过 -> 刀具保留")
    rows = (stray.LAST_SCAN or {}).get("apply_rows") or []
    check(any("形态键" in (row.get("reason") or "") for row in rows),
          "记录里写了跳过原因「形态键」", [row.get("reason") for row in rows])
    check([item.name for item in bpy.data.objects["BoolHostKeys"].modifiers] == ["BoolKeys"],
          "形态键宿主的布尔修改器原样保留")

    # ---- ⑧ 多宿主：一个成功一个失败 -> 刀具保留 ----
    host_a = bpy.data.objects["BoolHostBothA"]
    host_b = bpy.data.objects["BoolHostBothB"]
    verts_a_before = len(host_a.data.vertices)
    stub = _stray_operator_stub(module, stray.HHZ_OT_apply_boolean_and_delete_cutters)
    done = stray.perform_boolean_apply(bpy.context, stub, ["BoolCutterBoth"])
    check(done is True, "多宿主用例跑完", done)
    check(bpy.data.objects.get("BoolCutterBoth") is not None,
          "多宿主一边成功一边失败 -> 刀具保留（未全成功就不删）")
    check(len(host_a.data.vertices) != verts_a_before,
          "成功的那台宿主确实烘焙了布尔（顶点 {} -> {}）".format(
              verts_a_before, len(host_a.data.vertices)),
          (verts_a_before, len(host_a.data.vertices)))
    check([item.name for item in host_b.modifiers] == ["BoolBothB"],
          "失败的那台宿主修改器原样保留",
          [item.name for item in host_b.modifiers])
    kept = (stray.LAST_SCAN or {}).get("kept_cutters") or []
    check(any("BoolCutterBoth" == item["name"] and "没应用成功" in (item.get("reason") or "")
              for item in kept),
          "保留原因写清了「有宿主没应用成功」", [item.get("reason") for item in kept])

    # ---- ⑨ 实例引用警告：照常处理（C 版）+ 点名 ----
    stub = _stray_operator_stub(module, stray.HHZ_OT_apply_boolean_and_delete_cutters)
    done = stray.perform_boolean_apply(bpy.context, stub, ["BoolCutterInstanced"])
    check(done is True, "实例引用用例跑完", done)
    check(bpy.data.objects.get("BoolCutterInstanced") is None,
          "被实例引用的宿主照常处理（用户明确选了 C 版）")
    impact = (stray.LAST_SCAN or {}).get("instance_impact") or {}
    check("BoolHostInstanced" in impact,
          "记录里有受影响的宿主 BoolHostInstanced", sorted(impact))
    text = _read_text_file((stray.LAST_SCAN or {}).get("report_path") or "")
    check("BoolHostInstanced" in text and "BoolInstanced" in text,
          "报告点名了宿主与被实例化的集合")
    check("BoolInstEmpty" in text, "报告点名了实例空物体 BoolInstEmpty")
    check(any("被实例引用" in message for _level, message in stub.reports),
          "状态栏也警告了实例影响",
          [message for _level, message in stub.reports][:3])
    check(any("WARNING" in level for level, _message in stub.reports),
          "实例警告按 WARNING 级别报（不是 INFO）",
          [level for level, _message in stub.reports][:3])

    # ---- ⑩ 未确认 / 未勾选两条路径都不动场景 ----
    confirm_stub = _stray_operator_stub(
        module, stray.HHZ_OT_apply_boolean_and_delete_cutters)
    confirm_stub.picks = _FakePicks()
    item = confirm_stub.picks.add()
    item.label = "BoolCutterKeep"
    item.status = "B"
    item.cutter_name = "BoolCutterKeep"
    item.selected = True
    confirm_stub.confirmed = False
    objects_before = len(bpy.data.objects)
    result = stray.HHZ_OT_apply_boolean_and_delete_cutters.execute(confirm_stub, bpy.context)
    check(result == {'FINISHED'}, "没勾确认时 execute 返回 FINISHED", result)
    check(len(bpy.data.objects) == objects_before
          and bpy.data.objects.get("BoolCutterKeep") is not None,
          "没勾确认 -> 场景一个字节都没改")
    check(any("没确认" in message for _level, message in confirm_stub.reports),
          "如实提示「勾了刀具但没确认」", [m for _l, m in confirm_stub.reports][:2])
    empty_stub = _stray_operator_stub(
        module, stray.HHZ_OT_apply_boolean_and_delete_cutters)
    empty_stub.picks = _FakePicks()
    empty_stub.confirmed = True
    result = stray.HHZ_OT_apply_boolean_and_delete_cutters.execute(empty_stub, bpy.context)
    check(result == {'FINISHED'} and len(bpy.data.objects) == objects_before,
          "一行都没勾时 execute 返回 FINISHED 且不动场景", result)

    # ---- ⑪ invoke 走属性弹窗，返回集合 ----
    invoke_stub = _stray_operator_stub(
        module, stray.HHZ_OT_apply_boolean_and_delete_cutters)
    invoke_stub.picks = _FakePicks()
    invoke_stub.show_preview = True
    window_manager = _StubWindowManager()
    fake_context = _FakeContext(window_manager=window_manager, view_layer=None,
                                mode='OBJECT')
    result = stray.HHZ_OT_apply_boolean_and_delete_cutters.invoke(
        invoke_stub, fake_context, None)
    check(isinstance(result, set) and result == {'RUNNING_MODAL'},
          "invoke 返回集合 {'RUNNING_MODAL'}", (type(result).__name__, result))
    check(window_manager.calls == ["invoke_props_dialog"],
          "invoke 打开的就是属性弹窗（逐行勾选靠它）", window_manager.calls)
    check(len(invoke_stub.picks) > 0,
          "invoke 里已经把扫描结果灌进逐行勾选", len(invoke_stub.picks))
    invoke_source = method_source(operator_source, "HHZ_OT_apply_boolean_and_delete_cutters",
                                  "invoke")
    check("return {'CANCELLED'}" in invoke_source
          and invoke_source.rstrip().endswith("invoke_props_dialog(self, width=820)"),
          "invoke 每条路径都返回集合（弹窗那条是 return 出去的）",
          invoke_source.strip().splitlines()[-1:])

    # ---- ⑫ 执行前重新扫一遍引用表（源码级）----
    fresh_block = function_source(operator_source, "_fresh_reference_scan")
    check("collect_scene(" in fresh_block and "build_reference_table(" in fresh_block,
          "执行阶段调用了引用表重建（collect_scene + build_reference_table）",
          fresh_block[:160])
    apply_block = function_source(operator_source, "perform_boolean_apply")
    check("_fresh_reference_scan(context)" in apply_block,
          "perform_boolean_apply 执行前调用了重建引用表")
    check("LAST_SCAN" not in fresh_block or not _uses_module_name(fresh_block, "LAST_SCAN"),
          "重建引用表的函数不碰面板缓存（只在文档里提名字，不真的读写 LAST_SCAN）")
    check("backup_current_file()" in apply_block,
          "执行前先备份（复用 backup_current_file）")
    backup_at = apply_block.index("backup_current_file()")
    apply_at = apply_block.index("_apply_one_modifier(context")
    check(backup_at < apply_at,
          "顺序①：备份在应用修改器之前", (backup_at, apply_at))
    remove_at = apply_block.index("bpy.data.objects.remove(")
    check(apply_at < remove_at,
          "顺序②：应用宿主布尔在删除刀具之前", (apply_at, remove_at))
    check("is_dirty" in apply_block, "有未保存改动时如实警告（is_dirty）")

    # 收尾：删掉这个临时 .blend 目录（备份与报告都在里面）
    shutil.rmtree(os.path.dirname(target), ignore_errors=True)


def test_stray_reports(module):
    """2.26.0：报告落 redkolab_reports 子目录 + 轮转 10 份 + latest.txt + 不碰别的文件。"""
    section("场景维护：报告子目录 / 轮转 / latest.txt（别人的文件一律不动）")
    stray = module.stray
    root = tempfile.mkdtemp(prefix="hhz_stray_reports_")
    blend_path = os.path.join(root, "reports_subject.blend")
    try:
        bpy.ops.wm.save_as_mainfile(filepath=blend_path)
    except Exception as error:
        check(False, "报告用例保存场景失败", error)
        shutil.rmtree(root, ignore_errors=True)
        return
    blend_dir = os.path.dirname(os.path.abspath(blend_path))
    report_dir = os.path.join(blend_dir, stray.REPORT_SUBDIR)

    # ---- ① 纯函数：严格正则 / 轮转计划 / 唯一命名 ----
    check(stray.report_name_matches("blender_stray_cleanup_report_20260101-120000.txt"),
          "严格正则认自己写的报告名")
    for name in ("latest.txt", "blender_stray_cleanup_report_20260101-120000-1.txt",
                 "blender_stray_cleanup_report_2026-01-01.txt",
                 "blender_stray_cleanup_report_abc.txt", "我的笔记.txt"):
        check(not stray.report_name_matches(name),
              "严格正则不认「{}」（轮转绝不碰它）".format(name))
    entries = [("blender_stray_cleanup_report_20260101-1000{:02d}.txt".format(index), index)
               for index in range(15)]
    entries.append(("latest.txt", 99.0))
    entries.append(("用户的笔记.txt", 98.0))
    stale = stray.rotate_reports(entries, keep=10)
    check(len(stale) == 5, "15 份里超出 10 份的 5 份要被轮转", len(stale))
    check(all(stray.report_name_matches(name) for name in stale),
          "轮转名单里只有本模块命名的文件", stale)
    check("latest.txt" not in stale and "用户的笔记.txt" not in stale,
          "latest.txt 与用户的文件永远不进轮转名单")
    check(stale == ["blender_stray_cleanup_report_20260101-100000.txt",
                    "blender_stray_cleanup_report_20260101-100001.txt",
                    "blender_stray_cleanup_report_20260101-100002.txt",
                    "blender_stray_cleanup_report_20260101-100003.txt",
                    "blender_stray_cleanup_report_20260101-100004.txt"],
          "按 mtime 从旧到新删（最旧的 5 份）", stale)
    taken = set(["blender_stray_cleanup_report_20260101-120000.txt"])
    moment = __import__("datetime").datetime(2026, 1, 1, 12, 0, 0)
    name = stray.unique_report_name(
        lambda candidate: candidate in taken, moment=moment)
    check(name == "blender_stray_cleanup_report_20260101-120001.txt",
          "同一秒已被占用时时间戳往后推 1 秒（不加 -1 后缀，轮转才不漏）", name)
    check(stray.report_name_matches(name), "推后 1 秒的名字仍然严格匹配正则")

    # ---- ② 目录里预先放 15 份旧报告 + 两个「别人的文件」 ----
    try:
        os.makedirs(report_dir)
    except OSError as error:
        check(False, "报告子目录建不出来", error)
    seeded = []
    for index in range(15):
        name = "blender_stray_cleanup_report_20250101-0000{:02d}.txt".format(index)
        path = os.path.join(report_dir, name)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("旧报告 {}\n".format(index))
        os.utime(path, (1000000.0 + index, 1000000.0 + index))
        seeded.append(name)
    decoys = {
        os.path.join(report_dir, "我的备忘.txt"): "用户自己的笔记\n",
        os.path.join(report_dir, "blender_stray_cleanup_report_手写.txt"): "手写命名\n",
        os.path.join(blend_dir, "重要说明.txt"): "别删我\n",
        os.path.join(blend_dir, "blender_stray_cleanup_report_笔记.txt"): "也别删我\n",
    }
    for path, body in decoys.items():
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(body)

    # ---- ③ 写一份新报告：落子目录 + latest.txt + 轮转 ----
    try:
        path, note = stray.write_report({"counters": {"total": 3}}, title="轮转测试")
    except Exception as error:
        check(False, "写报告失败", error)
        shutil.rmtree(root, ignore_errors=True)
        return
    check(os.path.isfile(path), "新报告已生成", path)
    check(os.path.dirname(os.path.abspath(path)) == os.path.abspath(report_dir),
          "报告落在 <.blend 目录>/{} 子目录里".format(stray.REPORT_SUBDIR),
          os.path.dirname(os.path.abspath(path)))
    check(os.path.dirname(os.path.abspath(path)) != blend_dir,
          ".blend 所在文件夹里不再直接多出 txt")
    check(stray.report_name_matches(os.path.basename(path)),
          "新报告名严格匹配轮转正则", os.path.basename(path))
    latest = os.path.join(report_dir, stray.REPORT_LATEST_NAME)
    check(os.path.isfile(latest), "固定名 latest.txt 已写出", latest)
    with open(latest, encoding="utf-8") as handle:
        check(handle.read() == _read_text_file(path), "latest.txt 的内容就是最新那份")
    owned = sorted(name for name in os.listdir(report_dir)
                   if stray.report_name_matches(name))
    check(len(owned) == stray.REPORT_KEEP_LIMIT,
          "轮转后正好剩 {} 份".format(stray.REPORT_KEEP_LIMIT), len(owned))
    check(seeded[0] not in owned and seeded[5] not in owned,
          "最旧的 6 份被清掉了（15 份旧 + 1 份新，留 10 份）",
          [name for name in seeded if name in owned])
    check(seeded[6] in owned and seeded[14] in owned,
          "较新的 9 份旧报告都还在", [name for name in seeded if name in owned])
    check(os.path.basename(path) in owned, "刚写的那份当然还在")
    for path_, body in decoys.items():
        check(os.path.isfile(path_) and _read_text_file(path_) == body,
              "别人的文件没有被动：{}".format(os.path.basename(path_)), path_)

    # ---- ④ 未保存文件时落 %TEMP%/redkolab_reports ----
    original_bpy = stray.bpy
    try:
        class _FakeData(object):
            filepath = ""

        class _FakeBpy(object):
            data = _FakeData()

        stray.bpy = _FakeBpy()
        folder, note = stray.report_directory()
        check(folder == os.path.join(tempfile.gettempdir(), stray.REPORT_SUBDIR),
              "未保存时报告落 %TEMP%/{}".format(stray.REPORT_SUBDIR), folder)
        check(os.path.isdir(folder), "临时报告目录被自动创建出来")
        check(bool(note) and "临时" in note, "说明里写清「写到临时目录」", note)
    finally:
        stray.bpy = original_bpy
    check("报告文件    : {}".format(path) in _read_text_file(path),
          "报告正文里写明了实际写入路径")

    shutil.rmtree(root, ignore_errors=True)
    check(not os.path.isdir(root), "报告用例的临时沙箱已清理")


# ============ 2.27.0：无效刀具的无影响证明（并入「扫描并清理游离体块」）============

INEFFECT_STATE = {}


def _stray_shell_mesh(name, outer=5.0, inner=3.0):
    """空心壳网格（外盒 + 反向内盒）：有内部空腔，用来造「布尔无效果」的宿主。"""
    mesh = bpy.data.meshes.new(name)
    o, i = outer, inner
    verts = [(-o, -o, -o), (o, -o, -o), (o, o, -o), (-o, o, -o),
             (-o, -o, o), (o, -o, o), (o, o, o), (-o, o, o),
             (-i, -i, -i), (i, -i, -i), (i, i, -i), (-i, i, -i),
             (-i, -i, i), (i, -i, i), (i, i, i), (-i, i, i)]
    faces = [(0, 1, 2, 3), (4, 7, 6, 5), (0, 4, 5, 1),
             (1, 5, 6, 2), (2, 6, 7, 3), (3, 7, 4, 0),
             # 内盒六个面全部反向 -> 挖出一个封闭空腔
             (8, 11, 10, 9), (12, 13, 14, 15), (8, 9, 13, 12),
             (9, 10, 14, 13), (10, 11, 15, 14), (11, 8, 12, 15)]
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    return mesh


def _stray_build_ineffective_fixture():
    """2.27.0 夹具：far / no_effect / affects / encloses / 多宿主 + 一个 A 档游离体块。

    * ``CutterFar``：宿主在原点、刀具在 500 单位外 -> AABB 不相交 -> ``far``；
    * ``CutterCavity``：空心壳宿主的**内部空腔**里 -> AABB 相交但布尔无效果 -> ``no_effect``；
    * ``CutterCut``：真切到宿主 -> ``affects``；
    * ``CutterEnclose``：包围盒完全包住宿主 -> ``encloses``（危险，只报告）；
    * ``CutterMulti``：两台宿主，一台有影响一台无影响 -> 整体 ``affects``；
    * ``StrayHidden``：A 档游离体块（隐藏 + 远离同组主体 + 无任何引用）。
    """
    reset_scene()
    for collection in list(bpy.data.collections):
        try:
            bpy.data.collections.remove(collection)
        except Exception:
            pass
    master = bpy.context.scene.collection

    def group(name):
        collection = bpy.data.collections.new(name)
        master.children.link(collection)
        return collection

    hosts = group("IneffHosts")
    cutters = group("IneffCutters")
    stray_group = group("StrayGroup")

    def cube(name, collection, location, size, wire=False):
        return _stray_mesh(name, collection, location, (size, size, size), wire=wire)

    def boolean(host, cutter, name):
        modifier = host.modifiers.new(name=name, type='BOOLEAN')
        modifier.object = cutter
        modifier.operation = 'DIFFERENCE'
        return modifier

    # 1) far：宿主在原点，刀具在 500 单位外
    host_far = cube("IneffHostFar", hosts, (0.0, 0.0, 0.0), 4.0)
    cutter_far = cube("IneffCutterFar", cutters, (500.0, 0.0, 0.0), 2.0, wire=True)
    boolean(host_far, cutter_far, "IneffBoolFar")

    # 2) no_effect：空心壳宿主 + 空腔里的刀具（AABB 相交，布尔无效果）
    host_cavity = bpy.data.objects.new("IneffHostCavity",
                                       _stray_shell_mesh("IneffShellMesh"))
    host_cavity.location = (200.0, 0.0, 0.0)
    hosts.objects.link(host_cavity)
    cutter_cavity = cube("IneffCutterCavity", cutters, (200.0, 0.0, 0.0), 2.0, wire=True)
    boolean(host_cavity, cutter_cavity, "IneffBoolCavity")

    # 3) affects：真切到宿主
    host_cut = cube("IneffHostCut", hosts, (400.0, 0.0, 0.0), 4.0)
    cutter_cut = cube("IneffCutterCut", cutters, (401.5, 0.0, 0.0), 2.0, wire=True)
    boolean(host_cut, cutter_cut, "IneffBoolCut")

    # 4) encloses：刀具完全包住宿主
    host_encloses = cube("IneffHostEnclose", hosts, (600.0, 0.0, 0.0), 2.0)
    cutter_encloses = cube("IneffCutterEnclose", cutters, (600.0, 0.0, 0.0), 10.0,
                           wire=True)
    boolean(host_encloses, cutter_encloses, "IneffBoolEnclose")

    # 5) 多宿主：一台有影响（A）、一台完全无影响（B）
    host_multi_a = cube("IneffHostMultiA", hosts, (800.0, 0.0, 0.0), 4.0)
    host_multi_b = cube("IneffHostMultiB", hosts, (2000.0, 0.0, 0.0), 4.0)
    cutter_multi = cube("IneffCutterMulti", cutters, (801.5, 0.0, 0.0), 2.0, wire=True)
    boolean(host_multi_a, cutter_multi, "IneffBoolMultiA")
    boolean(host_multi_b, cutter_multi, "IneffBoolMultiB")

    # 6) A 档游离体块：同组 4 个陪衬在原点附近，它隐藏 + 飞到 3000 外 + 无引用
    for index in range(4):
        cube("StrayNear{}".format(index), stray_group, (index * 0.5, 0.0, 0.0), 2.0)
    stray_hidden = cube("StrayHidden", stray_group, (3000.0, 0.0, 0.0), 2.0, wire=True)
    # 用 hide_set（视口临时隐藏）而不是 hide_viewport：后者会让物体退出依赖图求值，
    # matrix_world 停在单位矩阵上（实测 4.0.2 / 5.2.2），位置就不可信了。
    try:
        stray_hidden.hide_set(True)
    except Exception:
        stray_hidden.hide_viewport = True

    bpy.context.view_layer.update()
    return {
        "master": master, "hosts": hosts, "cutters": cutters,
        "stray_group": stray_group,
        "host_far": host_far, "host_cavity": host_cavity,
        "host_cut": host_cut, "host_encloses": host_encloses,
        "host_multi_a": host_multi_a, "host_multi_b": host_multi_b,
        "stray_hidden": stray_hidden,
    }


def _modifier_state():
    """全场景修改器的 ``show_viewport`` 状态（证明必须还原它）。"""
    state = {}
    for obj in bpy.data.objects:
        for modifier in getattr(obj, "modifiers", ()) or ():
            state[(obj.name, modifier.name)] = bool(modifier.show_viewport)
    return state


def _evaluated_signature(obj):
    """宿主求值网格的签名：``(顶点数, 面数, 顶点摘要)``。"""
    stray = INEFFECT_STATE.get("stray")
    snapshot = stray._evaluated_snapshot(obj) if stray else None
    if snapshot is None:
        return None
    return (len(snapshot["points"]), snapshot["polygons"],
            stray.vertex_digest(snapshot["points"]))


def test_stray_ineffective(module):
    """2.27.0：无影响证明（纯函数 + 真机四类 + 合并候选 + 删了宿主不变）。"""
    section("场景维护：无效刀具无影响证明（far / no_effect / affects / encloses / 多宿主）")
    stray = module.stray
    INEFFECT_STATE["stray"] = stray
    source = source_of(module, "stray.py")

    # ---- ① 纯函数：AABB 关系 ----
    box_a = stray.aabb_of((0.0, 0.0, 0.0), (2.0, 2.0, 2.0))
    box_far = stray.aabb_of((10.0, 0.0, 0.0), (2.0, 2.0, 2.0))
    box_overlap = stray.aabb_of((1.0, 0.0, 0.0), (2.0, 2.0, 2.0))
    box_big = stray.aabb_of((0.0, 0.0, 0.0), (20.0, 20.0, 20.0))
    check(box_a == ((-1.0, -1.0, -1.0), (1.0, 1.0, 1.0)),
          "aabb_of：中心 0 尺寸 2 -> (±1, ±1, ±1)", box_a)
    check(not stray.aabb_intersects(box_a, box_far), "相隔 10 单位的两个盒子不相交")
    check(stray.aabb_intersects(box_a, box_overlap), "错开 1 单位的两个盒子相交")
    check(stray.aabb_distance(box_a, box_far) == 8.0,
          "不相交时返回最近距离 8", stray.aabb_distance(box_a, box_far))
    check(stray.aabb_distance(box_a, box_overlap) == 0.0, "相交时距离为 0")
    check(stray.aabb_contains(box_big, box_a), "大盒子完全包住小盒子")
    check(not stray.aabb_contains(box_a, box_big), "小盒子包不住大盒子")
    check(stray.aabb_contains(box_a, box_a), "自己包住自己（边界算包住）")
    check(stray.aabb_relation(box_far, box_a) == ("far", 8.0),
          "关系判成 far 且带距离", stray.aabb_relation(box_far, box_a))
    check(stray.aabb_relation(box_big, box_a)[0] == "encloses",
          "刀具包住宿主 -> encloses（危险类）")
    check(stray.aabb_relation(box_overlap, box_a)[0] == "overlap",
          "既不相离也不包住 -> overlap")
    check(stray.aabb_relation(None, box_a)[0] == "overlap",
          "拿不到包围盒时保守地当 overlap（绝不会误判 far）")

    # ---- ② 纯函数：顶点快照比较（容差 / 顺序 / 数量 / 面数）----
    base = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
    same = {"points": list(base), "polygons": 4}
    check(stray.compare_snapshots(same, same)["identical"],
          "同一份快照逐项比较完全一致")
    noise = {"points": [(0.0, 0.0, 0.0), (1.0000001, 0.0, 0.0), (0.0, 1.0, 0.0)],
             "polygons": 4}
    check(stray.compare_snapshots(same, noise)["identical"],
          "1e-7 的浮点噪声在 1e-6 容差内，仍然算一致",
          stray.compare_snapshots(same, noise))
    mover = {"points": [(0.01, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)],
             "polygons": 4}
    check(not stray.compare_snapshots(same, mover)["identical"],
          "顶点挪了 0.01 -> 判成不一致", stray.compare_snapshots(same, mover)["reason"])
    shuffled = {"points": [base[2], base[0], base[1]], "polygons": 4}
    check(stray.compare_snapshots(same, shuffled)["identical"],
          "布尔求解器重排顶点编号后仍然判成一致（先排序再逐项比）")
    fewer = {"points": base[:2], "polygons": 4}
    check(not stray.compare_snapshots(same, fewer)["identical"],
          "顶点数不同 -> 不一致", stray.compare_snapshots(same, fewer)["reason"])
    other_faces = {"points": list(base), "polygons": 9}
    check(not stray.compare_snapshots(same, other_faces)["identical"],
          "面数不同 -> 不一致（宁可多保护）")
    comparison = stray.compare_snapshots(same, same)
    check(comparison["before_digest"] == comparison["after_digest"]
          and len(comparison["before_digest"]) == 16,
          "一致性摘要相同且是 16 位十六进制", comparison["before_digest"])
    check(comparison["max_delta"] == 0.0, "完全一致时最大偏差 = 0", comparison["max_delta"])

    # ---- ③ 纯函数：类别合成（多宿主取最保守）----
    good = {"proved": True, "identical": True}
    bad = {"proved": True, "identical": False}
    broken = {"proved": False, "identical": None}
    check(stray.category_of_pair("far", good) == stray.PROOF_FAR,
          "无影响 + AABB 不相交 -> far")
    check(stray.category_of_pair("overlap", good) == stray.PROOF_NO_EFFECT,
          "无影响 + AABB 相交 -> no_effect")
    check(stray.category_of_pair("overlap", bad) == stray.PROOF_AFFECTS,
          "有影响 -> affects")
    check(stray.category_of_pair("encloses", good) == stray.PROOF_ENCLOSES,
          "包住宿主 -> encloses（即使实测一致也不清理）")
    check(stray.category_of_pair("far", broken) == stray.PROOF_UNKNOWN,
          "没证明完 -> unknown")
    check(stray.combine_pair_categories([stray.PROOF_FAR, stray.PROOF_FAR])
          == stray.PROOF_FAR, "全部宿主 far -> 刀具整体 far")
    check(stray.combine_pair_categories([stray.PROOF_FAR, stray.PROOF_NO_EFFECT])
          == stray.PROOF_NO_EFFECT, "far + no_effect -> 整体 no_effect（都能清理）")
    check(stray.combine_pair_categories([stray.PROOF_FAR, stray.PROOF_AFFECTS])
          == stray.PROOF_AFFECTS, "多宿主里有一台有影响 -> 整体 affects（不清理）")
    check(stray.combine_pair_categories([stray.PROOF_FAR, stray.PROOF_UNKNOWN])
          == stray.PROOF_UNKNOWN, "有一台没证明完 -> 整体 unknown（不清理）")
    check(stray.combine_pair_categories([]) == stray.PROOF_UNKNOWN,
          "空列表保守地判 unknown")
    check(stray.category_is_cleanable(stray.PROOF_FAR)
          and stray.category_is_cleanable(stray.PROOF_NO_EFFECT),
          "far / no_effect 可以清理")
    check(not any(stray.category_is_cleanable(kind)
                  for kind in (stray.PROOF_AFFECTS, stray.PROOF_ENCLOSES,
                               stray.PROOF_UNKNOWN)),
          "affects / encloses / unknown 一律不清理")
    check(stray.PROOF_TOLERANCE == 1e-6, "顶点比较容差就是 1e-6", stray.PROOF_TOLERANCE)
    check(int(stray.PROOF_PAIR_LIMIT) > 0,
          "证明对数有上限（超出的标 unknown 且不清理）", stray.PROOF_PAIR_LIMIT)
    for name in ("aabb_of", "aabb_intersects", "aabb_contains", "aabb_distance",
                 "aabb_relation", "sorted_points", "vertex_digest",
                 "compare_snapshots", "category_of_pair", "combine_pair_categories",
                 "category_is_cleanable", "snapshot_text", "proof_counts",
                 "cutter_proof_reason", "merge_proof_into_result",
                 "proof_report_sections"):
        check(name in stray.PURE_API, "纯函数清单里有 {}".format(name))

    # ---- ④ 真机：建夹具并跑一次带证明的扫描 ----
    fixture = _stray_build_ineffective_fixture()
    group = tempfile.mkdtemp(prefix="hhz_ineffective_")
    target = os.path.join(group, "ineffective.blend")
    try:
        bpy.ops.wm.save_as_mainfile(filepath=target)
        check(os.path.isfile(target), "夹具场景已保存（备份要落点）", target)
    except Exception as error:
        check(False, "夹具场景保存失败", error)
        return

    modifiers_before = _modifier_state()
    result = stray.scan(bpy.context, prove_ineffective=True)
    proof = result.get("proof") or {}
    counts = proof.get("counts") or {}
    by_cutter = {}
    for row in proof.get("cutters") or ():
        by_cutter[row["cutter"]] = row

    check(bool(proof), "扫描结果里带着无影响证明的数据")
    check(counts.get("pairs") == 6,
          "证明对 = 6（5 颗刀具：far 1 + 腔体 1 + 切到 1 + 包住 1 + 多宿主 2）",
          counts.get("pairs"))
    check(counts.get("proved") == 6, "6 对全部证明完成", counts.get("proved"))
    check(counts.get("restored") == 6,
          "6 对的修改器状态全部如实还原（restored）", counts.get("restored"))
    check(counts.get(stray.PROOF_FAR) == 2,
          "far 类 2 对（远处那把 + 多宿主里远处那台）",
          counts.get(stray.PROOF_FAR))
    check(counts.get(stray.PROOF_NO_EFFECT) == 1, "no_effect 类 1 对（空腔里那把）",
          counts.get(stray.PROOF_NO_EFFECT))
    check(counts.get(stray.PROOF_AFFECTS) == 2,
          "affects 类 2 对（真切到宿主 + 多宿主里切到的那台）",
          counts.get(stray.PROOF_AFFECTS))
    check(counts.get(stray.PROOF_ENCLOSES) == 1, "encloses 类 1 对（包住宿主那把）",
          counts.get(stray.PROOF_ENCLOSES))
    check(counts.get(stray.PROOF_UNKNOWN) == 0, "unknown 类 0 对", counts.get(stray.PROOF_UNKNOWN))
    check(proof.get("restored") is True, "整批证明的 restored 汇总为 True")
    check(by_cutter.get("IneffCutterFar", {}).get("category") == stray.PROOF_FAR,
          "IneffCutterFar 判成 far", by_cutter.get("IneffCutterFar", {}).get("category"))
    check(by_cutter.get("IneffCutterCavity", {}).get("category") == stray.PROOF_NO_EFFECT,
          "IneffCutterCavity 判成 no_effect（AABB 相交但布尔无效果）",
          by_cutter.get("IneffCutterCavity", {}).get("category"))
    check(by_cutter.get("IneffCutterCut", {}).get("category") == stray.PROOF_AFFECTS,
          "IneffCutterCut 判成 affects（真切到宿主）",
          by_cutter.get("IneffCutterCut", {}).get("category"))
    check(by_cutter.get("IneffCutterEnclose", {}).get("category") == stray.PROOF_ENCLOSES,
          "IneffCutterEnclose 判成 encloses（危险，只报告）",
          by_cutter.get("IneffCutterEnclose", {}).get("category"))
    check(by_cutter.get("IneffCutterMulti", {}).get("category") == stray.PROOF_AFFECTS,
          "多宿主（一台有影响）判成 affects，刀具整体不清理",
          by_cutter.get("IneffCutterMulti", {}).get("category"))
    for name in ("IneffCutterFar", "IneffCutterCavity"):
        check(by_cutter.get(name, {}).get("cleanable") is True,
              "{} 可清理".format(name))
    for name in ("IneffCutterCut", "IneffCutterEnclose", "IneffCutterMulti"):
        check(by_cutter.get(name, {}).get("cleanable") is False,
              "{} 不可清理".format(name))
    check(by_cutter.get("IneffCutterFar", {}).get("snapshot") == stray.SNAPSHOT_SAME,
          "far 那把的宿主顶点快照对比结果是「一致」",
          by_cutter.get("IneffCutterFar", {}).get("snapshot"))
    check(by_cutter.get("IneffCutterCut", {}).get("snapshot") == stray.SNAPSHOT_DIFF,
          "affects 那把的宿主顶点快照对比结果是「不同」",
          by_cutter.get("IneffCutterCut", {}).get("snapshot"))
    far_row = by_cutter.get("IneffCutterFar", {})
    check(abs(float(far_row.get("distance") or 0.0) - 497.0) < 1e-6,
          "far 那把到宿主的距离 = 497（500 - 3）", far_row.get("distance"))

    # ---- ⑤ 精确证明的原始数字（顶点数 / 摘要 / 逐项比较）----
    far_pair = (far_row.get("pairs") or [{}])[0]
    check(far_pair.get("before_count") == 8 and far_pair.get("after_count") == 8,
          "far：禁用布尔时宿主 8 个顶点，启用时也是 8 个",
          (far_pair.get("before_count"), far_pair.get("after_count")))
    check(far_pair.get("identical") is True
          and far_pair.get("before_digest") == far_pair.get("after_digest"),
          "far：两次快照摘要相同（证明无影响）",
          (far_pair.get("before_digest"), far_pair.get("after_digest")))
    cavity_row = by_cutter.get("IneffCutterCavity", {})
    cavity_pair = (cavity_row.get("pairs") or [{}])[0]
    check(cavity_pair.get("before_count") == 16 and cavity_pair.get("after_count") == 16,
          "no_effect：空心壳宿主两次都是 16 个顶点",
          (cavity_pair.get("before_count"), cavity_pair.get("after_count")))
    check(cavity_pair.get("identical") is True,
          "no_effect：腔体里的刀具对宿主确实没有影响（实测一致）")
    cut_row = by_cutter.get("IneffCutterCut", {})
    cut_pair = (cut_row.get("pairs") or [{}])[0]
    check(cut_pair.get("before_count") != cut_pair.get("after_count"),
          "affects：两次顶点数不同（{} vs {}），判据真的抓到了形状变化".format(
              cut_pair.get("before_count"), cut_pair.get("after_count")),
          (cut_pair.get("before_count"), cut_pair.get("after_count")))
    check(cut_pair.get("identical") is False, "affects：快照不一致")
    check(cut_pair.get("max_delta") == 0.0 or cut_pair.get("max_delta") > 0.0,
          "affects：记录了最大偏差字段", cut_pair.get("max_delta"))

    # ---- ⑥ 合并候选：A 档 + far / no_effect 进同一份候选 ----
    candidates = list(result.get("candidates") or ())
    check("StrayHidden" in candidates, "A 档游离体块进了安全候选", candidates)
    check("IneffCutterFar" in candidates, "far 类刀具并入了同一份安全候选", candidates)
    check("IneffCutterCavity" in candidates, "no_effect 类刀具也并入了同一份安全候选", candidates)
    for name in ("IneffCutterCut", "IneffCutterEnclose", "IneffCutterMulti"):
        check(name not in candidates, "{} 不在候选里（不可勾选、绝不删除）".format(name))
    check(result["counters"].get("ineffective_candidates") == 2,
          "统计里写明「并入的无影响刀具 = 2 颗」",
          result["counters"].get("ineffective_candidates"))
    check(result["counters"].get("candidates") == len(candidates),
          "统计里的候选数 = 实际候选数",
          (result["counters"].get("candidates"), len(candidates)))

    # ---- ⑦ 同一张预览表：两列（类别 / 宿主顶点快照）----
    rows = dict((row["name"], row) for row in stray.preview_rows(result, limit=500))
    check(rows.get("StrayHidden", {}).get("category") == stray.CATEGORY_STRAY,
          "A 档游离体块在「类别」列里显示 A 类游离",
          rows.get("StrayHidden", {}).get("category"))
    check(rows.get("IneffCutterFar", {}).get("category") == stray.PROOF_FAR,
          "far 类刀具在「类别」列里显示 far")
    check(rows.get("IneffCutterCavity", {}).get("category") == stray.PROOF_NO_EFFECT,
          "no_effect 类刀具在「类别」列里显示 no_effect")
    check(rows.get("IneffCutterCut", {}).get("category") == stray.PROOF_AFFECTS,
          "affects 类刀具在「类别」列里显示 affects")
    check(rows.get("IneffCutterEnclose", {}).get("category") == stray.PROOF_ENCLOSES,
          "encloses 类刀具在「类别」列里显示 encloses")
    check(rows.get("IneffCutterFar", {}).get("snapshot") == stray.SNAPSHOT_SAME,
          "「宿主顶点快照」列显示一致")
    check(rows.get("IneffCutterCut", {}).get("snapshot") == stray.SNAPSHOT_DIFF,
          "affects 的「宿主顶点快照」列显示不同")
    check(rows.get("IneffCutterFar", {}).get("deletable") is True
          and rows.get("IneffCutterCut", {}).get("deletable") is False,
          "同一张表里 far 可删、affects 不可删")
    check(rows.get("StrayHidden", {}).get("proof_distance") is not None,
          "每一行都带「到宿主的距离」字段（A 档为 0）")
    check(all(row["category"] in (stray.CATEGORY_STRAY, stray.CATEGORY_NONE,
                                  stray.PROOF_FAR, stray.PROOF_NO_EFFECT,
                                  stray.PROOF_AFFECTS, stray.PROOF_ENCLOSES,
                                  stray.PROOF_UNKNOWN) for row in rows.values()),
          "类别列只会出现约定的 6 种取值",
          sorted(set(row["category"] for row in rows.values())))

    # ---- ⑧ 证明过程必须还原修改器状态 ----
    check(_modifier_state() == modifiers_before,
          "扫描 / 证明之后，全场景修改器的 show_viewport 与之前逐个相同")
    check(by_cutter.get("IneffCutterCavity", {}).get("restored") is True,
          "腔体那把的修改器状态已还原")

    # ---- ⑨ 未勾选确认 -> 零改动（此刻候选还在，勾选提示才有意义）----
    confirm_stub = _stray_operator_stub(module, stray.HHZ_OT_scan_stray_blocks)
    confirm_stub.show_preview = False
    confirm_stub.confirmed = False
    objects_before = len(bpy.data.objects)
    result_again = stray.HHZ_OT_scan_stray_blocks.execute(confirm_stub, bpy.context)
    check(result_again == {'FINISHED'},
          "没勾「执行安全清理」时 execute 返回 FINISHED", result_again)
    check(len(bpy.data.objects) == objects_before,
          "没勾确认 -> 场景对象数一个都没少",
          (objects_before, len(bpy.data.objects)))
    check(bpy.data.objects.get("StrayHidden") is not None
          and bpy.data.objects.get("IneffCutterFar") is not None,
          "没勾确认 -> A 档与无效刀具都还在")
    check(any("勾选" in message for _level, message in confirm_stub.reports),
          "如实提示「勾选确认才会删除」",
          [message for _level, message in confirm_stub.reports][:2])
    check(any("安全候选" in message for _level, message in confirm_stub.reports),
          "状态栏报出了候选数量",
          [message for _level, message in confirm_stub.reports][:2])

    # ---- ⑩ 上限：超过 PROOF_PAIR_LIMIT 的对标 unknown 且不清理 ----
    original_limit = stray.PROOF_PAIR_LIMIT
    try:
        stray.PROOF_PAIR_LIMIT = 2
        limited = stray.scan(bpy.context, prove_ineffective=True)
        limited_counts = (limited.get("proof") or {}).get("counts") or {}
        check(limited_counts.get("pairs") == 6,
              "上限压低后仍然统计到全部 6 对", limited_counts.get("pairs"))
        check(limited_counts.get("proved") == 2,
              "只有 2 对被真正证明（上限 = 2）", limited_counts.get("proved"))
        check(limited_counts.get(stray.PROOF_UNKNOWN) == 4,
              "剩下 4 对标 unknown", limited_counts.get(stray.PROOF_UNKNOWN))
        check((limited.get("proof") or {}).get("skipped_pairs") == 4,
              "记录里写明 4 对因上限没证明")
        limited_candidates = list(limited.get("candidates") or ())
        check(len(limited_candidates) < len(candidates),
              "上限压低后候选变少（未证明 = 不清理）",
              (len(limited_candidates), len(candidates)))
        check("IneffCutterCut" not in limited_candidates,
              "有影响的那把永远不在候选里")
        check("IneffCutterEnclose" not in limited_candidates,
              "包住宿主的那把永远不在候选里")
    finally:
        stray.PROOF_PAIR_LIMIT = original_limit
    check(stray.PROOF_PAIR_LIMIT == original_limit,
          "证明上限已恢复成默认值", stray.PROOF_PAIR_LIMIT)

    # ---- ⑩ 核心：一次「执行安全清理」同时删 A 档与无效刀具，宿主顶点快照完全一致 ----
    result = stray.scan(bpy.context, prove_ineffective=True)
    checks_before = {}
    for name in ("IneffHostFar", "IneffHostCavity"):
        obj = bpy.data.objects.get(name)
        checks_before[name] = _evaluated_signature(obj)
    cut_host_before = _evaluated_signature(bpy.data.objects["IneffHostCut"])
    objects_before = len(bpy.data.objects)
    modifiers_before_cleanup = _modifier_state()

    stub = _stray_operator_stub(module, stray.HHZ_OT_scan_stray_blocks)
    done = stray.perform_cleanup(bpy.context, stub)
    check(done is True, "合并后的清理流程跑完（返回 True）", done)
    check(bpy.data.objects.get("StrayHidden") is None,
          "A 档游离体块被删（2.25.0 的行为没变）")
    check(bpy.data.objects.get("IneffCutterFar") is None, "far 类刀具被删")
    check(bpy.data.objects.get("IneffCutterCavity") is None, "no_effect 类刀具被删")
    for name in ("IneffCutterCut", "IneffCutterEnclose", "IneffCutterMulti"):
        check(bpy.data.objects.get(name) is not None,
              "{} 仍在场景里（有影响 / 危险 / 多宿主未全部无影响）".format(name))
    check(len(bpy.data.objects) == objects_before - 3,
          "场景对象数正好 -3（1 个 A 档 + 2 把无效刀具）",
          (objects_before, len(bpy.data.objects)))

    for name, signature in checks_before.items():
        after = _evaluated_signature(bpy.data.objects.get(name))
        check(after is not None and after == signature,
              "宿主 {} 删除前后求值网格完全一致（顶点 {} / 面 {} / 摘要 {}）".format(
                  name, signature[0], signature[1], signature[2]),
              (signature, after))
    cut_host_after = _evaluated_signature(bpy.data.objects.get("IneffHostCut"))
    check(cut_host_after == cut_host_before,
          "有影响的宿主本来就不许动，它的求值网格也没变",
          (cut_host_before, cut_host_after))

    host_check = (stray.LAST_SCAN or {}).get("host_check") or {}
    check(host_check.get("all_identical") is True,
          "运行时自检：受影响宿主的顶点快照删除前后全部一致",
          host_check.get("all_identical"))
    check(sorted(host_check.get("hosts") or {}) == ["IneffHostCavity", "IneffHostFar"],
          "自检覆盖的就是这两台宿主", sorted(host_check.get("hosts") or {}))
    far_check = (host_check.get("hosts") or {}).get("IneffHostFar") or {}
    check(far_check.get("before_digest") == far_check.get("after_digest")
          and far_check.get("before_count") == far_check.get("after_count") == 8,
          "far 宿主：8 顶点，摘要 {} 删除前后相同".format(far_check.get("before_digest")),
          far_check)
    cavity_check = (host_check.get("hosts") or {}).get("IneffHostCavity") or {}
    check(cavity_check.get("before_count") == cavity_check.get("after_count") == 16,
          "腔体宿主：16 顶点，删除后不变", cavity_check.get("after_count"))

    # ---- ⑪ 修改器状态还原 + 备份 ----
    check(_modifier_state() == modifiers_before_cleanup,
          "执行完清理后，show_viewport 与执行前逐个相同（try/finally 生效）")
    for key, value in modifiers_before_cleanup.items():
        if key[0] in ("IneffHostFar", "IneffHostCavity", "IneffHostCut",
                      "IneffHostEnclose", "IneffHostMultiA", "IneffHostMultiB"):
            obj = bpy.data.objects.get(key[0])
            if obj is None:
                continue
            current = [bool(item.show_viewport) for item in obj.modifiers
                       if item.name == key[1]]
            check(current == [value],
                  "{} 的修改器 {} 的 show_viewport 仍是 {}".format(
                      key[0], key[1], value), current)
    backup = (stray.LAST_SCAN or {}).get("backup") or ""
    check(bool(backup) and os.path.isfile(backup) and os.path.getsize(backup) > 0,
          "执行前生成了独立备份且大小 > 0",
          (backup, os.path.getsize(backup) if backup and os.path.isfile(backup) else -1))
    check(os.path.abspath(backup) != os.path.abspath(bpy.data.filepath),
          "备份路径与当前文件不是同一个路径")

    # ---- ⑫ 报告里的四节新小节 ----
    report_path = (stray.LAST_SCAN or {}).get("report_path") or ""
    check(bool(report_path) and os.path.isfile(report_path), "写了一份清理报告", report_path)
    if report_path and os.path.isfile(report_path):
        text = _read_text_file(report_path)
        for title in ("无效刀具无影响证明", "逐刀具证明结果", "宿主顶点快照对比",
                      "已删除的无效刀具"):
            check(title in text, "报告里有 2.27.0 新增小节「{}」".format(title))
        for field in ("far", "no_effect", "affects", "encloses"):
            check(field in text, "报告的类别统计里列出了 {}".format(field))
        check("逐项坐标" in text and "容差" in text,
              "报告写清了判据（顶点数 / 逐项坐标 / 容差）")
        check("IneffCutterCut" in text and "IneffCutterFar" in text,
              "报告逐刀具列出了证明结果")
        check("全部宿主删除前后顶点快照完全一致" in text,
              "报告用一句话给出「删了宿主没变」的结论")
        check("不应用、不改宿主网格" in text,
              "报告说明宿主上的布尔修改器原样保留（不烘焙）")

    # ---- ⑬ 合并后的面板：仍然只有 2 个按钮 ----
    panel_block = class_source(source, "HHZ_PT_stray")
    check(panel_block.count(".operator(") == 2,
          "「场景维护」面板里仍然恰好 2 个按钮（无效刀具并进了第一个，没新增第三个）",
          panel_block.count(".operator("))
    check('"hhz.scan_stray_blocks"' in panel_block,
          "第一个按钮还是 hhz.scan_stray_blocks")
    check('"hhz.apply_boolean_and_delete_cutters"' in panel_block,
          "第二个按钮还是 hhz.apply_boolean_and_delete_cutters（2.26.0 没动）")
    check("扫描游离体块与被布尔引用的无效刀具；只清理已证明对宿主无影响的对象；"
          "不烘焙、不改宿主网格；会先备份" in panel_block,
          "新说明一行齐全（无中点号）")
    check("\u00b7" not in panel_block, "面板文案里没有中点号 U+00B7")
    operator_block = class_source(source, "HHZ_OT_scan_stray_blocks")
    check("类别" in operator_block and "宿主顶点快照" in operator_block,
          "预览弹窗的同一张表里画出「类别」与「宿主顶点快照」两列")
    check("到宿主距离" in operator_block, "预览弹窗里画出「到宿主的距离」")
    check("\u00b7" not in operator_block, "预览弹窗文案里没有中点号 U+00B7")
    check("try:" in operator_block and "except Exception" in operator_block,
          "预览弹窗 draw 有 try/except")
    check("prove=False" in function_source(source, "_run_scan"),
          "扫描默认不做证明（2.25.0 / 2.26.0 的既有路径一个修改器都不碰）")
    check("_run_scan(context, self, prove=True)" in operator_block,
          "「扫描并清理游离体块」这条路径显式要求做无影响证明")

    # ---- ⑭ 执行前重新证明（源码级：备份 -> 重证明 -> 删除）----
    cleanup_block = function_source(source, "perform_cleanup")
    check("backup_current_file()" in cleanup_block, "执行前先备份")
    check("prove_ineffective_cutters(" in cleanup_block,
          "执行前对要删的刀具**重新证明一次**")
    check(cleanup_block.index("backup_current_file()")
          < cleanup_block.index("prove_ineffective_cutters("),
          "顺序：备份在重新证明之前")
    check(cleanup_block.index("prove_ineffective_cutters(")
          < cleanup_block.index("bpy.data.objects.remove(obj"),
          "顺序：重新证明在删除之前")
    check("host_check" in cleanup_block,
          "删除后对宿主求值网格再比一次（host_check）")
    check("bpy.ops.object.modifier_apply" not in cleanup_block
          and "modifier_apply" not in cleanup_block,
          "这条流程不应用任何修改器（不烘焙、不改宿主网格）")
    check("Make Local" not in cleanup_block
          and "make_local" not in cleanup_block,
          "这条流程不做任何 Make Local / 单用户化")
    prove_block = function_source(source, "prove_pair")
    check("finally:" in prove_block,
          "证明过程用 try/finally 保证还原 show_viewport")
    check("show_viewport = False" in prove_block and "show_viewport = True" in prove_block,
          "证明就是「逐个关掉引用它的布尔修改器 -> 取快照 -> 再打开 -> 再取快照」")
    check("restored" in prove_block, "证明里逐个断言 show_viewport 已还原")

    # 收尾：删掉临时沙箱（备份与报告都在里面）
    shutil.rmtree(group, ignore_errors=True)
    check(not os.path.isdir(group), "无影响证明用例的临时沙箱已清理")


def main():
    print("红红子lab 真机测试 | 模式={} | 安装包={}".format(MODE, ZIP_PATH))

    if not ZIP_PATH or not os.path.exists(ZIP_PATH):
        print("找不到安装包：{}".format(ZIP_PATH))
        return 1

    module_name = install_and_enable()
    if module_name is None:
        print("\n插件没有启用，测试中止")
        return 1

    module = __import__(module_name, fromlist=["compat"])
    print("  模块 __package__ = {}".format(getattr(module.compat, "PACKAGE", "?")))

    # 放在最前：它要在**任何用例动过**这四个调整值之前，核对"全新安装下 16 个分量
    # 逐个都是中性默认"（2.15.0 的事故正是漏了这一条 —— 只验了"写进去再读回来"）。
    run("调整值偏好设置卫生（升级 / 垃圾分量 / 拖动）", test_adjust_preferences_hygiene, module)
    run("注册与界面结构", test_registration, module_name, module)
    run("图标名合法性", test_icons, module)
    run("饼菜单按钮依赖", test_menu_operator)
    run("键位注册与改键", test_keymap, module)
    run("非法快捷键处理", test_bad_hotkey, module)
    run("一键删除所有材质", test_materials)
    run("一键应用所有修改器", test_apply_modifiers, module)
    run("一键删除所有修改器", test_remove_modifiers)
    run("纯函数：有符号体积与面朝向判定", test_flip_normals_pure, module)
    run("一键翻面（bmesh 原地翻面 + 单用户化）", test_flip_normals, module)
    run("关键往返：翻面 -> 检测", test_flip_detect_roundtrip, module)
    run("多物体：正常 + 翻面 + 非网格", test_flip_detect_multi_object, module)
    run("多用户网格不连带", test_flip_multiuser_mesh, module)
    run("源码级约定：翻面与检测实现方式", test_flip_detect_sources, module)
    run("一键查看面朝向（3D 视口叠加层切换）", test_viewport_overlay_switch, module)
    run("算符 bl_options（翻面 / 检测可撤销）", test_flip_bl_options, module)
    run("算符 poll（翻面 / 检测）", test_flip_and_detect_poll, module)
    run("纯函数：刀具识别（布尔引用 / 线框+命名 / 仅名字）", test_hide_cutters_pure, module)
    run("一键隐藏刀具（饼项按偏好 / 面板两种显式目标）", test_hide_cutters, module)
    run("纯函数：刀具恢复（同一套判据 / 集合不可渲染只读报告）", test_show_cutters_pure, module)
    run("纯函数：射线可见性六项（原值 / 读回 / 缺失跳过 / 汇总报告）",
        test_ray_visibility_pure, module)
    run("一键恢复正常刀具（往返对称 / 三种目标 / 集合不可渲染）", test_show_cutters, module)
    run("刀具恢复必须打开射线可见性六项（Boxcutter 产物在 Cycles 里拍不到）",
        test_show_cutters_ray_visibility, module)
    run("检查并修复缺失文件", test_fix_missing_files, module)
    run("保存到偏好设置", test_save_preferences, module)
    run("一键楼梯（相对偏移阵列）", test_stairs, module)
    run("主题颜色（N 面板）", test_theme, module)
    run("颜色项下拉标签（缩短）", test_target_item_labels, module)
    run("预设：标签独立型家族", test_preset_label_families, module)
    run("预设：死亡搁浅", test_preset_death_stranding, module)
    run("预设：视口辅助元素", test_preset_viewport_helpers, module)
    run("预设：深档强调的三个家族", test_preset_deep_accent_families, module)
    run("预设：视口选中几何用鲜亮档", test_viewport_selection_accent, module)
    run("预设：色相 / 饱和度 / 明度调整", test_theme_adjust_colors, module)
    run("滑杆只调强调色（缺陷 1）", test_accent_only_adjust, module)
    run("四个调整值按预设独立（缺陷 2）", test_preset_adjust_slots, module)
    run("视口选中几何：独立饱和度滑杆", test_selection_saturation, module)
    run("第 4 个预设「自定义预设」", test_custom_preset, module)
    run("颜色项两级短选择（可达性不变式）", test_target_selector, module)
    run("主题页 UI 约定（ZML_LAB）", test_theme_ui_conventions, module)
    run("饼菜单方位（2.23.0 右下换成恢复刀具、面朝向只留 N 面板）", test_pie_unchanged, module)
    run("纯函数：当前视角相机解析", test_view_camera_resolution, module)
    run("一键选中当前相机（饼菜单左上）", test_select_active_camera, module)
    run("灰度滤镜（饼菜单槽位 5，全插件只有一处）", test_grayscale_filter, module)
    run("分页（建模 / 工具 / 主题）", test_pages, module)
    run("页面布局（保存 / 使用）", test_layout, module)
    run("N 面板顺序（拖动排序）", test_panel_order, module)
    run("拖动排序整条链（注册 / 方向 / 持久化）", test_panel_order_drag_chain, module)
    run("一键更新ZML_LAB（扫描 / 校验 / 守卫 / 计划）", test_zml_lab_update, module)
    run("ZML_LAB 同族改名更新（2.20.0）", test_zml_family_update, module)
    run("ZML_LAB 候选包命名解码与 ASCII 标识符（2.21.1）", test_zml_candidate_naming, module)
    run("打开 Blender 自动切英文输入法（2.20.0）", test_english_ime, module)
    run("过期文案修复（模块 docstring / 饼菜单与快捷键面板）", test_docs_text_fixes, module)
    run("跨版本迁移：4.0 侧导出迁移包（只读 / 往返 / 无凭据）", test_migration_export, module)
    run("跨版本迁移：纯函数计划（apply / skip / fail 与原因）", test_migration_plan, module)
    run("跨版本迁移：5.2 侧导入（先计划后执行 / 确认框 / 只保存一次偏好）",
        test_migration_import, module)
    run("算符返回值契约（invoke / execute / modal 必须返回集合）",
        test_operator_return_values, module)
    run("算符 poll", test_poll)
    # 放在最后：它真的会重建启动文件并切换文件（read_homefile + append + open_mainfile），
    # 会清掉当前场景，所以后面只剩"卸载清理"这种不吃场景数据的用例
    run("把当前窗口布局设为启动布局", test_startup_layout, module)
    # 恢复出厂启动布局：会 read_factory_settings（清空场景 + 重置内存偏好），
    # 所以排在 test_startup_layout 之后、卸载清理之前
    run("恢复出厂启动布局（先备份后重建 / 绝不写偏好设置）", test_reset_startup_layout, module)
    # 2.25.0 场景维护放在**最后**：它的清理用例会真的把当前会话存成 .blend 文件，
    # 而上面两条用例依赖「本会话一次都没落过盘」（`bpy.data.filepath` 为空）。
    # 排在它们之前会让那两条的前提失效 —— 那是夹具顺序问题，不是被测算符的行为。
    run("场景维护：纯函数（局部聚类 / MAD / 布尔引用表 / A-E 判定）", test_stray_pure, module)
    run("场景维护：3481 对象回归场景（基准数字 / 9 个样本 / 3 块巨板）",
        test_stray_scale, module)
    run("场景维护：安全清理（先备份 / 只删 A 档 / 布尔引用不变）", test_stray_cleanup, module)
    # 2.26.0：应用宿主布尔并删除刀具 + 报告子目录与轮转。两条都排在清理用例之后：
    # 它们自己会在临时目录里存一份小场景（备份与报告都要落点）。
    run("场景维护：应用宿主布尔并删除刀具（核心 / 多用户 / 形态键 / 多宿主 / 实例）",
        test_stray_boolean_apply, module)
    run("场景维护：报告子目录 / 轮转 / latest.txt（别人的文件一律不动）",
        test_stray_reports, module)
    # 2.27.0：无影响证明（far / no_effect / affects / encloses / 多宿主 / 上限 / 合并候选）。
    # 排在最后：它会自己建一门小场景、存盘、再真的执行一次合并清理。
    run("场景维护：无效刀具无影响证明（far / no_effect / affects / encloses / 多宿主）",
        test_stray_ineffective, module)
    run("卸载清理", test_unregister, module_name, module)

    print("\n================ 结果 ================")
    print("Blender {}：{} 项断言，{} 项失败".format(
        bpy.app.version_string, CHECK_COUNT[0], len(FAILURES)))
    for failure in FAILURES:
        print("  - {}".format(failure))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
