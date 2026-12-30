# -*- coding: utf-8 -*-
"""用户信任与上手相关的纯函数/文案（隐私说明、Key 指南、示例图纸、重跑队列）。

2026-12-30 竞品调研（NTrans）后新增：竞品把隐私话术、零门槛入口、术语资产
做成显性卖点；本模块把我们真实的数据流写明，并提供可离线测试的小工具。
文案必须与 app.py 的实际行为一致，改数据流时同步改这里。
"""
import os
from typing import List, Dict

ARK_CONSOLE_URL = "https://console.volcengine.com/ark"

KEY_GUIDE_MD = f"""**没有火山方舟 Key？按这 4 步拿（约 5 分钟）**

1. 打开[火山方舟控制台]({ARK_CONSOLE_URL})，注册火山引擎账号并完成实名认证。
2. 在「开通管理」里开通一个豆包语言模型（新用户通常有免费额度，以控制台显示为准；建议开启「安全体验模式」，超额自动停用防误扣费）。
3. 在「在线推理 → 接入点」创建接入点，复制形如 `ep-xxxx` 的**接入点 ID**，填到上面的「接入点 ID」。
4. 在「API Key 管理」创建 Key，复制形如 `ark-xxxx` 的 **API Key**，填到上面的「API Key」。

费用量级：一张普通图纸通常几分到几毛钱（按 token 计费，结果页会显示本次实际用量与估算费用）。Key 只在你自己的火山方舟账户扣费，本工具不收钱、也看不到你的账单。
"""

PRIVACY_MD = """**🔒 隐私与数据说明（请先看完再上传敏感图纸）**

- **图纸文件**：上传后保存在服务器临时目录用于翻译，超过 24 小时会在页面加载时自动清理；翻译结果文件也在服务器临时目录，下载后请自行保管。
- **发给谁**：从图纸提取的**文字**会发送到你自己配置的火山方舟 API（用你自己的 Key）做翻译；开启 AI 整图规划/复核/视觉审核时，页面预览图也会发送。数据处理受火山引擎服务条款约束。
- **API Key**：只在当前会话中使用，不写入图纸、不进共享词库；不要把 Key 发给任何人。
- **翻译缓存**：原文→译文对照会缓存在服务器上，相同文字下次直接复用、省费用。
- **共享术语库（默认开）**：新翻出的短术语（如 `FIRE DAMPER=防火阀`）会并入共享词库并同步到 GitHub，供全公司复用、省 token、统一译法。入库前有自动过滤：**只收短的通用工程术语**，设备位号、尺寸规格、合同/项目/图纸编号、文件路径、长句、客户/项目专名等词条会被自动拦截，不入库、不外泄，结果页会显示入库/过滤条数。共享词库只含术语对，不含图纸文件、文件名和项目信息；在术语词典区主动上传的术语文件同样先过滤再入库。介意的话，取消勾选下方「把新术语加入共享词库」即可，本次翻译不受影响。
- **敏感项目**：涉密图纸请勿上传到公开部署的网页版；建议本地部署本工具，或先脱敏（删图签项目名/地址）再翻译。
"""

SAMPLE_PROFESSION = "暖通通风专业"
SAMPLE_NAME = "sample_ventilation.dxf"


def existing_queue(queue: List[Dict]) -> List[Dict]:
    """重跑队列过滤：只保留磁盘上仍存在的文件（24h 清理后给出明确提示）。"""
    out = []
    for item in queue or []:
        path = (item or {}).get("path", "")
        if path and os.path.isfile(path):
            out.append({"name": item.get("name") or os.path.basename(path), "path": path})
    return out


def build_sample_drawing(path: str) -> str:
    """生成合成示例图纸（暖通小图，无真实项目信息），展示缩略语/多行聚合/对照表。"""
    import ezdxf

    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.MM
    msp = doc.modelspace()
    # 房间框线
    for (x0, y0, x1, y1) in [(0, 0, 6000, 4000), (6000, 0, 10000, 4000)]:
        msp.add_lwpolyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], close=True)
    texts = [
        ("MECHANICAL PLANT ROOM", (3000, 3400), 300),
        ("MALE LOCKER", (8000, 3400), 300),
        ("SUPPLY AIR DUCT 500x400", (3000, 2600), 220),
        ("FIRE DAMPER FD-01", (3000, 2100), 220),
        ("EAD", (1500, 1500), 220),
        ("FAD", (4500, 1500), 220),
        ("CORRIDOR 1", (8000, 2100), 220),
        ("GENERAL NOTES:", (500, 900), 220),
    ]
    for text, (x, y), h in texts:
        msp.add_text(text, dxfattribs={"height": h}).set_placement((x, y))
    msp.add_mtext(
        "1. ALL DUCTWORK SHALL BE GALVANIZED STEEL.\n"
        "2. FIRE DAMPERS SHALL BE INSTALLED AT FIRE WALLS.",
        dxfattribs={"char_height": 200, "width": 8000},
    ).set_location((500, 650))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    doc.saveas(path)
    return path
