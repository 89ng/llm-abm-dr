"""Create a short reader-facing Chinese report from verified study summaries."""
import argparse
import csv
import html
import json
import re
from collections import defaultdict
from pathlib import Path

NAMES = {"ideal_room_tracking":"理想室温追踪", "wcc_fixed_terminal":"WCC 固定末端",
         "wcc_proportional_terminal":"WCC 比例末端", "wcc_hysteresis_terminal":"WCC 迟滞末端"}


def report(matrix_path):
    matrix_path = Path(matrix_path).resolve()
    root = matrix_path.parent
    out = root/"analysis"
    s = json.loads((out/"summary.json").read_text())
    matrix = json.loads(matrix_path.read_text())
    if not s["complete"]:
        raise ValueError("main report requires a completed matrix")
    n, reps = len(matrix["selected_ids"]), len({t["replicate_id"] for t in matrix["tasks"]})
    def measure(mode, window, metric="thermal_kWh", arm="delta", statistic="mean"):
        return s["modes"][mode]["windows"][window][metric][arm][statistic]
    table = []
    for mode, name in NAMES.items():
        if mode not in s["modes"]: continue
        table.append([name, f'{measure(mode,"evaluation",arm="no_dr"):.2f}',
            f'{measure(mode,"evaluation",arm="dr"):.2f}',
            f'{-measure(mode,"event"):.3f}',f'{measure(mode,"recovery"):.3f}',
            f'{-measure(mode,"evaluation"):.3f}',
            f'{-measure(mode,"evaluation","hvac_electricity_kWh"):.3f}',
            f'{measure(mode,"evaluation","occupied_degree_hours"):+.3f}'])
    table = [["0.000" if cell == "-0.000" else cell for cell in row] for row in table]
    headings = ["控制结构", "无 DR 供热", "有 DR 供热", "事件削减", "事件后多供热", "72h 少供热", "72h 少用电", "越界度时变化"]
    rows = list(csv.DictReader((root/"paired_metrics.csv").open()))
    grouped = defaultdict(list)
    for r in rows:
        if r["window"] == "evaluation": grouped[r["household_id"]].append(float(r["no_dr_occupied_degree_hours"]))
    worst = sorted(((sum(v)/len(v), h) for h,v in grouped.items()), reverse=True)[:3]
    worst_text = "、".join(f"家庭 {h}（跨设备与重复平均 {v:.1f} K·h）" for v,h in worst)
    participation = []
    adverse = []
    for mode, m in s["modes"].items():
        p, r, a = m["participation"], m["recovery"], m["adverse_outcomes"]
        participation.append([NAMES[mode], f'{p["dr_accepted"]}/{p["actually_offered_person_events"]}',
             str(p["zero_magnitude_acceptances"]),str(p["dr_apply_executed"]),str(p["dr_apply_rejected"]),
             str(p["dr_withdrawn"]),str(p["restore_executed"]),str(r["censored_at_0_1C_pairs"])])
        adverse.append(f'{NAMES[mode]}：{a["higher_total_final_energy_pairs"]} 个配对的总最终能源增加，'
                       f'{a["higher_occupied_discomfort_pairs"]} 个配对的有人不舒适度时增加；'
                       f'期末平均储热差 {r["residual_storage_kWh"]["mean"]:+.3f} kWhₜₕ/户。')
    pheaders = ["结构", "接受/已提供", "零幅度接受", "DR 实际执行", "DR 控制拒绝", "退出", "恢复执行", "期末温差>0.1K"]
    prop = s["modes"].get("wcc_proportional_terminal")
    key_message = (f'比例末端平均每户在两小时事件中减少供热 {-measure("wcc_proportional_terminal","event"):.3f} kWhₜₕ，'
                   f'随后 52 小时恢复期多用 {measure("wcc_proportional_terminal","recovery"):.3f} kWhₜₕ，'
                   f'72 小时合计减少 {-measure("wcc_proportional_terminal","evaluation"):.3f} kWhₜₕ。') if prop else ""
    def table_html(headers, data):
        return '<div class="table"><table><thead><tr>'+''.join(f'<th>{html.escape(h)}</th>' for h in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join(f'<td>{html.escape(c)}</td>' for c in row)+'</tr>' for row in data)+'</tbody></table></div>'
    table_content, ptable = table_html(headings,table), table_html(pheaders,participation)
    example = s.get("representative", {})
    example_row = example.get("paired_full_window", {})
    example_name = NAMES.get(example_row.get("mode"), "设备")
    example_description = (
        f'主过程图采用{example_name}，家庭 {example.get("household_id", "—")}、重复 {example_row.get("replicate_id", "—")}。'
        'WCC 根据室外温度调节供水，比例末端依据房间温度误差连续调节开度，是本研究优先采用的机械恒温阀等效近似。'
        '选例限定在实际执行 DR 且发生居民舒适调温的案例，再按重复与家庭编号排序；用于展示反馈机制。'
        '设备参数仍使用已声明的工程先验。'
    )
    example_story = ''
    if (example_row.get("mode"), example.get("household_id"), example_row.get("replicate_id")) == ("wcc_proportional_terminal", "251", "r000"):
        example_story = ('<p>本例在 18:00 接受 DR，目标 20→18°C，供热由约 1.85 kW 降至零，室温从 19.41°C 缓慢下降。'
            '19:50 的舒适调温先把目标升至 18.5°C，随后因冷不适继续升到 19、19.5°C。居民已取得控制权，事件结束时共享层保留这个新目标。</p>'
            '<p>事件供热减少 3.429 kWhₜₕ；72 小时供热 134.400→130.004 kWhₜₕ，同时在家冷不适增加 0.571 K·h。'
            '观察期结束时室温仍低 0.32°C、储热仍少 1.721 kWhₜₕ，因此图中的 4.397 kWhₜₕ 是有限观察期能耗差，恢复状态仍需随能耗一起读。</p>')
    findings = [key_message,
        "固定末端没有有效的本地设定点通道。居民参与确认与实际控制分开记录；这个权限场景下，固定末端的 DR 供热差为零。",
        f'迟滞末端在恢复期几乎补回事件削减；72 小时 HVAC 电耗平均增加 {measure("wcc_hysteresis_terminal","evaluation","hvac_electricity_kWh"):.3f} kWh/户，并有 {s["modes"]["wcc_hysteresis_terminal"]["recovery"]["censored_at_0_1C_pairs"]} 个配对在期末仍相差超过 0.1 K。',
        f"绝对舒适暴露集中在少数家庭：{worst_text}。配对变化应与这些基线水平一起阅读；供热容量和末端参数的工程假设需要优先核查。"]
    commands = f'''# 本地 WSL Bash：完整新输出，不覆盖已有证据
cd /home/zhang/llm_abm/outputs/parameterized_study_2026-10-13/worktree
bash scripts/run_parameterized_study.sh /home/zhang/llm_abm/outputs/parameterized_reproduction

# 仅重新绘制当前结果（无需重跑物理）
PYTHONPATH=src:../plot_deps /home/zhang/llm_abm/.venv/bin/python -m urban_energy.study.analysis \\
  --matrix {matrix_path}
'''
    source = f"{root.parent}/worktree"
    mechanism_path = out/"mechanism_notes.html"
    mechanism_notes = mechanism_path.read_text(encoding="utf-8") if mechanism_path.exists() else ""
    body = f'''<header><p class="eyebrow">参数化住户 · 冬季供暖 · 离线机制研究</p>
<h1>调温与需求响应：削减之后，多少能量会回来？</h1>
<p class="lead">{html.escape(key_message)}</p>
<p>对照相同家庭、活动输入、典型年天气和冻结画像，比较四种设备下的需求响应（DR）接受、执行、恢复及舒适代价。</p>
<a class="button" href="#comparison">阅读四模式结果</a></header>
<main><section id="comparison"><h2>事件内削减与完整观察期的结果</h2>
<p>以下均值覆盖全部 {n} 户 × {reps} 次重复，包含拒绝、零幅度与不可执行情况；结果条件于 20°C 初温及冻结的 14 天预热历史，每户评价 72 小时。供热使用 kWhₜₕ，电耗使用 kWh，舒适变化使用有人冷、热偏离固定舒适带的合计 K·h。“少供热”为无 DR 减 DR，包含观察期末储热与持续目标差；事件后多供热为 DR 减无 DR。</p>{table_content}
<p class="note">WCC 指室外温度补偿供水控制。比例末端是连续调节阀的等效结构；迟滞末端按温差阈值开关。表中的样本均值用于机制比较，采用载体与热惯性有目的选样。</p>
<ul>{''.join('<li>'+html.escape(t)+'</li>' for t in findings[1:])}</ul></section>
<section id="mechanism"><h2>WCC 比例末端下，居民怎样调温并改变恢复过程？</h2>
<p>{html.escape(example_description)}</p>
<p>蓝色为无 DR，红色为有 DR；浅色横带是固定舒适带，竖向阴影是两小时事件。在家时段、实际控制与居民动作同时展示，供热功率与最终电力分列。观察居民自主调温后目标与室温的演变，以及事件结束后的恢复路径。</p>
<figure><img src="01_household_event.png" alt="WCC比例末端的DR与舒适调温机制示例"><figcaption>主过程图采用比例末端；四模式的全样本比较保留在下方。<a href="01_household_event.pdf">矢量 PDF</a></figcaption></figure>{example_story}</section>
{mechanism_notes}
<section><h2>削减、恢复补热与期末储热差分别有多大？</h2>
<p>上两行保留两臂的绝对平均功率，横轴为距离 DR 开始的小时数；热功率与电功率使用各自单位。每行四种设备共用纵轴。底行给出家庭×重复的事件削减、事件后多供热和72小时少供热分布；箱体为中位数与四分位，点为配对结果。各时间窗的量同时受恢复路径和期末储热影响。</p>
<figure><img src="02_reduction_and_recovery.png" alt="四种设备的绝对功率和配对削减恢复分布"><figcaption>最终电力均值包含非电供热家庭的零电力通道；其他载体在数据表中各自核算。<a href="02_reduction_and_recovery.pdf">矢量 PDF</a></figcaption></figure>
{ptable}<p class="note">接受率分母是实际提供的 person-event；每人每事件去重。零幅度接受单列。退出分母可取接受数。期末温差超过 0.1 K 表示本观察窗内仍有状态差，应同时查看储热与目标状态。</p>
<ul>{''.join('<li>'+html.escape(t)+'</li>' for t in adverse)}</ul></section>
<section><h2>哪些家庭承担了舒适代价？</h2>
<p>每列是一种控制结构。第一行给出各家庭 72 小时绝对供热，第二行给出有人时的绝对不舒适度时；第三行将配对能耗变化与配对舒适变化联系起来。能耗差越负越省能，舒适差越正越不利。浅色点保留随机重复，较大点汇总同户重复；不把这些条件分布解释为人群置信区间。</p>
<figure><img src="03_household_energy_comfort.png" alt="家庭绝对供热舒适与配对差异"><figcaption>绝对水平帮助识别原先已有的供暖不足。<a href="03_household_energy_comfort.pdf">矢量 PDF</a></figcaption></figure></section>
<section><h2>结果适用于怎样的场景？</h2>
<p>输入是同事提供的一天参数化随机活动、家庭占用与电器负荷，按日循环回放；洛桑 EPW 提供典型气象年天气。每户用一个代表性决策者，家庭负荷和得热只计一次。温度偏好 20°C、舒适带 19–22°C 来自声明先验；预测类别在实体与重复内一次采样，DR 接受与日常反馈使用分离随机流。</p>
<p>主结果从同一 14 天预热 checkpoint 出发：预热决策检查为 900 秒，评价检查为 300 秒，物理子步为 60 秒；两臂日常舒适反馈始终开启。事件为评价第一天 18–20 点，随后观察恢复 52 小时。所有预热能量与舒适累计量从正式指标中排除。</p>
<p>调查的舒适等级未提供数值偏好或冷热方向；预测表没有独立日常调温频率，因此日常频率采用显式类别先验。设备容量按建筑 signature 与住宅面积份额分配；COP、效率、WCC 和末端参数均记录为工程假设。太阳得热因字段尺度待确认而关闭；未知载体保持独立计量。</p>
<details><summary>查看初始化、数值网格与敏感性范围</summary>
<p>不同初温会触发不同居民调温，长期留下不同目标。三个低、中、高热惯性家庭的 7/14 天对照中，48 个端点比较有 29 个温差超过 0.1 K；最高热惯性的固定末端家庭在 14 天后仍相差 0.591 K。当前结果条件于已规定的初温与预热历史。</p>
<p>主批从同一完整预热状态把行为检查从 900 秒改为 300 秒后，比例末端平均配对供热差从 −0.103 变为 −0.111 kWhₜₕ/户，单户单重复最大变化为 3.351 kWhₜₕ。该户在 19:50 先提交舒适调温，取得控制权；20:00 事件结束时共享层保留居民目标。检查网格因此改变恢复分支。迟滞物理子步 60→30→15 秒的独立十户复核中，配对热量差变化仅 0.00655%。</p>
<p>另有十户三重复的比例末端先验筛选，均使用完整 300 秒预热和评价：默认每户净削减 0.222 kWhₜₕ；双倍反应率下，事件削减基本相同、恢复补热增多，净削减缩到 0.018 kWhₜₕ。窄舒适带 19.5–21°C 提高基础供热，净削减 0.136 kWhₜₕ。跨舒适带比较另用共同 19–22°C 参考重评，避免混合温度与阈值两种变化。详表保存在 grid_comparison 和 sensitivity_comparison。</p></details>
<details><summary>查看样本筛选、核验与公共交接</summary>
<p>985 户候选中，849 户热参数完整；其中 847 户有完整轨迹和总负荷，再排除 5 户明确无热源，研究池为 842 户。125 户缺住宅面积，11 户缺比热容量；358 缺轨迹，669 缺 60 格总负荷。所有 94,404 个有限聚合负荷值均与具名分项和不同，保留原聚合语义。881 个 EGID 中有 82 个重复，作为原型复用处理。</p>
<p>真实类别与概率覆盖全量 985+985 画像；entity_crosswalk 的五个输入摘要和全部身份重新验证通过。数值核验以实际 dt、区间能量和累计舒适端点差进行；代表案例另做独立积分、非空状态恢复、输出密度不变和物理子步复核。公共 runner、DRSessionManager、仲裁和热物理均复用已验收版本。</p>
<p>公共可观测性问题 PAR-OBS-01：一条参与日志把恢复时间写为 0；实际执行与反馈正确。当前统计依据 step/feedback 区间时间，最小复现保存在 baseline_review。公共层源码未在本研究中修改。</p></details></section>
<section><h2>下载与复现</h2><p><a href="../paired_metrics.csv">完整配对指标 CSV</a> · <a href="summary.json">分载体与分布汇总 JSON</a> · <a href="../matrix.json">冻结实验矩阵</a></p>
<details><summary>本地 WSL Bash 复现命令与源码位置</summary><pre>{html.escape(commands)}</pre><p>研究源码：<code>{html.escape(source)}</code>。固定共享基线 main 0a654f3 / vendor e3479ee；每批保留独立源码快照、配置、画像、随机种子、输入摘要及最终 checkpoint。</p></details>
<p class="note">权威报告：{html.escape(str(out/'report.html'))}。Windows 预览副本仅用于阅读，计算和记录以 WSL 原件为准。</p></section></main>'''
    body = re.sub(r'<img src="([^"]+)"([^>]*)>',
                  lambda m: f'<a href="{m[1]}" target="_blank" title="点击查看原始分辨率"><img src="{m[1]}"{m[2]}></a>',body)
    css = '''body{margin:0;background:#f5f4f0;color:#21312e;font:17px/1.75 system-ui,"Segoe UI","Microsoft YaHei",sans-serif}header,main{max-width:1140px;margin:auto;padding:48px 32px}header{padding-top:64px;padding-bottom:28px}h1{font-size:40px;line-height:1.3;max-width:860px;margin:10px 0 22px}h2{font-size:25px;line-height:1.4;margin:0 0 18px}.eyebrow{font-size:14px;color:#50685d;letter-spacing:.06em}.lead{font-size:22px;max-width:1000px}.button{display:inline-block;background:#254f41;color:white;padding:10px 20px;border-radius:7px;text-decoration:none;margin:14px 0}section{background:white;padding:32px;margin:0 0 24px;border-radius:12px;border:1px solid #e0e5df}a{color:#235a73}img{display:block;width:100%;height:auto}figure{margin:22px -12px 8px}figcaption,.note{font-size:14px;color:#53645f}table{border-collapse:collapse;width:100%;font-size:14px;line-height:1.55}th,td{padding:11px 10px;text-align:right;border-bottom:1px solid #dfe5e0;white-space:nowrap}th:first-child,td:first-child{text-align:left}th{background:#eef3ef}.table{overflow-x:auto;margin:24px 0}li{margin:12px 0}details{border-top:1px solid #dfe5e0;padding:18px 0}summary{cursor:pointer;font-weight:650}pre{overflow:auto;background:#f3f5f3;padding:20px;font-size:13px;line-height:1.55}code{overflow-wrap:anywhere}@media(max-width:720px){header,main{padding:22px 16px}section{padding:22px 18px}h1{font-size:30px}.lead{font-size:19px}figure{margin:18px -8px}body{font-size:16px}}'''
    document = f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>参数化住户调温与DR研究</title><style>{css}</style>{body}</html>'
    (out/"report.html").write_text(document,encoding="utf-8")
    md = ["# 参数化住户调温与 DR：第一批离线结果", "", *findings, "",
          f"研究：{n} 户 × {reps} 次重复 × 四设备 × DR/无 DR；14 天预热，72 小时评价。", "",
          "|"+"|".join(headings)+"|", "|"+"|".join(["---"]*len(headings))+"|"]
    md += ["|"+"|".join(r)+"|" for r in table]
    md += ["", "单位：供热 kWh_th/户；电耗 kWh/户；舒适变化 K·h/户。重复条件于同一循环活动轨迹。", "", *adverse,
           "", "主结果从14天900s预热checkpoint分叉，以300s行为检查和60s物理子步评价；预热指标全部排除。画像、天气、活动、策略RNG与初态在两臂相同。", "",
           "阅读完整报告与三幅主图：", str(out/"report.html"), "", "本地 WSL Bash：", "```bash",commands,"```", "",
           "独立复核与公共PAR-OBS-01交接见worktree/docs/reviews/REVIEW_2026-10-13_PARAMETERIZED_STUDY.md。"]
    (out/"REPORT.md").write_text("\n".join(md),encoding="utf-8")
    return out/"report.html"


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--matrix",required=True,type=Path)
    print(report(p.parse_args().matrix))
