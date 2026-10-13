"""Render the energy-accounting and household-profile follow-up evidence."""
import argparse
import csv
import html
import json
from pathlib import Path


def table(headers, rows):
    style = ' style="white-space:normal;text-align:left;min-width:90px"'
    return '<div class="table"><table><thead><tr>'+''.join(f'<th{style}>{html.escape(x)}</th>' for x in headers)+'</tr></thead><tbody>'+''.join('<tr>'+''.join(f'<td{style}>{html.escape(str(x))}</td>' for x in row)+'</tr>' for row in rows)+'</tbody></table></div>'


def render(root):
    root = Path(root)
    a = json.loads((root/'followup_mechanisms/case_attribution/energy_attribution.json').read_text())
    s = json.loads((root/'current300/analysis/summary.json').read_text())
    metrics_keys = {'no_dr':'no_dr_original_metrics', 'original_dr':'with_dr_original_metrics',
                    'return20':'counterfactual_household_metrics', 'hold20':'hold20_household_metrics'}
    labels = {'no_dr':'无 DR', 'original_dr':'当前 DR：后续居民目标',
              'hold20':'20:00 后固定保持 20°C', 'return20':'20:00 回 20°C，随后继续自主调温'}
    rows = []
    for arm in ('no_dr','original_dr','hold20','return20'):
        m = next(r for r in a[metrics_keys[arm]] if r['window']=='evaluation')
        e = a[arm]['evaluation']
        rows.append([labels[arm],f'{e["thermal_kWh"]:.3f}',
                     f'{e["thermal_kWh"]-a["no_dr"]["evaluation"]["thermal_kWh"]:+.3f}',
                     f'{e["temperature_end_C"]:.3f}',f'{float(m["occupied_cold_degree_hours"]):.3f}'])
    totals = a['original_attribution']['evaluation']
    reduction = totals['no_dr_minus_changed_thermal_kWh']
    stored = totals['no_dr_minus_changed_storage_change_kWh']
    loss = totals['no_dr_minus_changed_envelope_loss_kWh']
    held_effect = a['hold20']['evaluation']['thermal_kWh']-a['original_dr']['evaluation']['thermal_kWh']
    actual = next(r for r in a['with_dr_original_metrics'] if r['window']=='evaluation')
    cold_h = float(actual['uncomfortable_occupied_s'])/3600
    cold_dh = float(actual['occupied_cold_degree_hours'])
    body = f'''<section id="interpretation"><h2>4.40 kWh 的观察期差值由什么组成？</h2>
<p>当前恢复规则保护居民后续目标。19:50 的“减轻 DR 负担”通过普通设定点请求执行，取得持久控制权，20:00 自动恢复因此被标记为 superseded。之后室温回到 19–22°C 带内，日常策略停止继续上调。<strong>临时调整 DR 幅度与长期采用新目标，在现有意图表达中合并了；这是一项需要细化的研究假设。</strong></p>
{table(['时刻','动作','实际含义'],[
 ['18:00','接受一次 DR；共享层执行 20→18°C','同刻两条记录分别为参与协议与一次设备执行'],
 ['19:50','DR comfort relief：18→18.5°C','冷不适触发减小当前 DR 幅度；同时取得控制权'],
 ['20:00','事件结束；superseded','原恢复动作被居民新目标替代'],
 ['20:40 / 23:10','Daily comfort adjustment：19 / 19.5°C','事件后的日常舒适反馈']])}
<p>在相同初态、天气和内部得热下，72 小时少供热 <strong>{reduction:.3f} kWhₜₕ = 期末少储热 {stored:.3f} + 围护散热减少 {loss:.3f}</strong>。前一项占 {stored/reduction:.1%}，后一项占 {loss/reduction:.1%}；这是热平衡的精确分解。</p>
<p>另通过原共享 runner 做两种事件结束后回 20°C 的诊断，事件结束前全 21 户状态一致，其他 20 户全程不变。表中 Δ供热 = 该情景 − 无 DR；单位为 kWhₜₕ、°C、有人冷侧 K·h。</p>
{table(['情景','72h 供热','Δ供热','末室温','冷度时'],rows)}
<p>以“20:00 后保持 20°C”为明确参照，持续较低目标的轨迹效应为 <strong>{held_effect:.3f} kWhₜₕ，占原差值 {held_effect/reduction:.1%}</strong>。其中已经包含额外的期末少储热 {a['hold20_vs_original_storage_kWh']:.3f} kWhₜₕ；目标轨迹与储热是重叠的两种分解。保持 20°C 后仍少供热约 0.992，其中约 0.964 来自散热减少、0.028 来自残余储热差。</p>
<p>“保持 20°C”是隔离目标影响的控制诊断，后续住户目标受场景约束。若只回 20°C 一次并保留自然反馈，20:40 又因冷升至 20.5°C，观察期热量比无 DR 多 1.491。恢复目标、居民反馈和期末热状态需要联合定义。此处主指标采用“事件削减”及“72 小时供热量差”。</p>
<details><summary>当前舒适指标具体怎样计算？</summary>
<p><strong>本批确实使用固定的室内空气温度带 19–22°C；所有家庭偏好温度先验为 20°C。</strong>冷度时 = ∫ 有人标记 × max(19 − T_air, 0) dt；热度时 = ∫ 有人标记 × max(T_air − 22, 0) dt。dt 以小时计，同时记录越界时长。DR 目标改变时，评价带保持固定。</p>
<p>本例 {cold_dh:.3f} K·h 对应约 {cold_h:.2f} 小时低于 19°C，越界期间平均仅低约 {cold_dh/cold_h:.3f} K。因此幅度与持续时间应一起读。这里衡量的是“有人时空气温度越界暴露”。</p>
<p>每户一位代表者，使用家庭是否有人的布尔轨迹，睡眠时仍累计。模型未纳入衣着、代谢率、湿度、风速和平均辐射温度；数值温度带来自先验。调查舒适等级保留为证据，DR 可接受降温类别与舒适带分别定义。</p></details>
<details><summary>控制结构与家庭条件怎样影响结果？</summary>
<p>WCC 固定末端保留固定开度，实际供热仍随供水、室温变化；本场景无本地设定点执行通道，中央 WCC 调整尚未作为 DR 臂测试。比例末端连续改变开度，存在稳态偏差；迟滞末端改变开关周期相位，事件削减较强、恢复补热也较强。</p>
<p>同一个 20°C 指令给出的基线服务不同：251 无 DR 时，理想追踪、比例、迟滞的平均室温分别约 20.000、19.538、20.044°C。比例末端距冷侧阈值的余量更小。当前模式比较包含控制结构、参数及其基线温度差；后续应补相近基准室温/暴露下的比较。</p>
{table(['家庭条件','本批证据','解释'],[
 ['已有供热不足：284 / 389','比例末端基线冷度时约 806.50 / 117.78；DR 增量均 0','先核容量、供水与散热器参数；284 基准室温约 7.8°C，需优先做合理性筛查'],
 ['冷侧余量小、全程在家：788 / 251','比例末端仅 4/210 对新增冷暴露，全部来自这两户；788 占 93%','事件初温约 19.4°C，热时间常数约 39 / 43h，事件两小时均在家'],
 ['可关闭负荷且暴露较少：691','三次执行各削热约 6.598 kWhₜₕ，新增冷度时 0','事件仅在家 0.25h，时间常数 69h；载体 unknown，按热量资源报告'],
 ['本样本的电网资源：947','唯一非零执行事件削电 4.124 kWh；十重复平均 0.412 kWh','其他两户电供热住宅分别未参与，或目标变化没有形成物理削减'],
 ['无室温反馈的过热：407','固定末端在家平均约 28.34°C；比例末端约 21.03°C','低传热系数、内部得热与全开末端造成积热']])}
<p>这些是热学、设备、在家时间与抽样行为的条件画像。意愿与接受率的关联受模型概率映射设定；偏好温度、舒适带及日常调节频率仍是先验。当前证据支持机制分层，社会人口与真实住户偏好的规律需要外部验证。</p></details>
<p class="note">补充证据：研究根目录 followup_mechanisms/case_attribution 与 household_profiles，保留热平衡、反事实脚本及逐户逐重复表。既有主实验数据保持原样。</p></section>'''
    out = root/'current300/analysis/mechanism_notes.html'
    out.write_text(body,encoding='utf-8')
    return out


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--root',type=Path,required=True)
    print(render(p.parse_args().root))
