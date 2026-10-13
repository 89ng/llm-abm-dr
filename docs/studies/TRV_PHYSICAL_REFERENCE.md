# Mechanical TRV reference for the parameterized study

This note fixes the physical meaning of occupant actions before further model changes. The research reference is a specified Danfoss RA2000 sensor/valve combination. Local market share and each dwelling's installed model remain unmeasured.

## Control chain

The occupant changes the thermostatic head setting. Local sensor temperature and that mechanical setting determine spindle position; valve geometry and commissioning preset determine conductance; differential pressure determines flow. The WCC supply temperature then enters radiator heat transfer.

The same chain was discussed in “梳理项目历程并规划下一阶段” (`01a0cd2c-4abf-7b92-b96b-adbf6e4f1a4f`). That discussion retained continuous proportional control as the preferred mechanical approximation and identified valve-head versus representative-room temperature as an uncertainty.

Danfoss identifies saturated-vapour bellows, a setting spring and spindle. Its technical diagrams show displacement depending on setting and sensed temperature, with pressure influence, sensor dynamics and frictional hysteresis. See [RA2000 / RA-FN / RA-G, pp.6–8](https://assets.danfoss.com/documents/latest/107294/AI006186403833en-010201.pdf).

## Separate quantities

| Quantity | Meaning |
|---|---|
| Occupant dial setting | Mechanical temperature reference; the calibration depends on the sensor model and temperature-scale convention |
| RA-N preset 1–7/N | Commissioning capacity setting concealed by the fitted sensor |
| Spindle lift | Mechanical position resulting from the current force balance |
| Valve conductance k_v | Hydraulic property at the current lift and preset |
| Water flow | Conductance combined with valve differential pressure |

[RA-N p.2](https://assets.danfoss.com/documents/latest/107224/AI003986403848en-010201.pdf) supplies preset capacities. A given preset's rated k_v and full-lift k_vs are distinct. The preset capacity table does not map occupant dial positions to flow.

[RA2000 sensor p.3](https://assets.danfoss.com/documents/latest/107870/AI015186402271en-010601.pdf) shows both Xp=0 and Xp=2 K temperature scales. The retrieved document is AI015186402271en-010602, 12/2025. RA2990/92 dial 3 reads 20°C and 18°C on those respective rows; RA506x uses 22°C and 20°C. Model inputs must preserve the selected scale convention.

## Current approximation and next calibration

Current study code computes `u = clip((room_target_C + 1 - T_air)/2, 0, 1)` and `m_dot = u * max_flow`. Thus a 20°C target gives full/half/zero flow at 19/20/21°C. These parameters are study priors, with room air used directly as the sensor proxy.

A compact model can use the measured conductance curve directly:

`q_v [m³/h] = Phi_valve,preset(T_close(setting) - T_sensor) * sqrt(delta_p [bar])`.

The RA-FN15 example has k_v=0.22/0.43/0.57/0.73 at Xp=0.5/1/1.5/2 K and k_vs=0.90 ([p.3](https://assets.danfoss.com/documents/latest/107294/AI006186403833en-010201.pdf)). Use this as a body-specific calibration reference; RA-N requires its own preset-dependent characteristic.

Retain occupant temperature-setting actions and the existing shared DR lifecycle. Calibrate the closing-temperature convention, conductance curve and declared pressure condition. Treat local sensing bias and response time as shared, bounded sensitivity settings where dwelling-specific data are unavailable. Scale household-equivalent radiator capacity separately from individual valve data. Update CPU and JAX implementations together when the model is changed.

## Reference scenarios

Normal mechanical TRV operation retains temperature feedback between human actions. A genuinely manual valve retains its manually selected position. Fixed conductance is an explicit structural reference. A failed thermostatic head requires a specified failure mechanism; no dial-to-fixed-flow calibration has been established for that case.

The previously identified manual-opening resolver omission is an independent software-interface issue. Its repair supports actuators that truly accept opening commands. It supplies no evidence for mapping a normal thermostatic-head dial directly to a fixed opening.

Official PDFs, rendered pages and the evidence inventory are retained under `outputs/parameterized_study_2026-10-13/reassessment_2026-10-13/danfoss/`. Existing simulation results and main report were unchanged during this source review.
