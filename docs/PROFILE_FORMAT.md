# Battery Discharge Profile Format Specification

Coin Cell Battery Simulator accepts discharge profiles in **JSON** (`.json`) and **CSV** (`.csv`).

Original imported data points (`raw_points`, `x_unit`, `y_unit`) are always preserved separately from normalized NumPy interpolation arrays.

## Supported Curve Types (`axis_type`)

1. `time_vs_voltage` — Elapsed discharge time (units: `s`, `min`, `h`, `d`) vs voltage (`V` or `mV`). Must be strictly increasing in X.
2. `capacity_vs_voltage` — Discharged capacity (units: `mAh`, `Ah`, `uAh`) vs voltage (`V` or `mV`). Must be strictly increasing in X.
3. `soc_vs_voltage` — Remaining State of Charge (units: `%`, `percent`, `fraction`) vs voltage (`V` or `mV`). Must be strictly monotonic (ascending or descending) within 0–100%.

## Verification Status (`verification_status`)

- `verified_datasheet`: Digitized directly from official manufacturer documentation with URL and revision recorded.
- `user_measured`: Obtained from user lab measurements.
- `illustrative_generic`: Generic illustrative example curve (**NOT** manufacturer-certified data).

## JSON Format Example

```json
{
  "profile_id": "example_cr2032_user_measured",
  "name": "Lab Measured CR2032 (20°C, 15 kΩ)",
  "manufacturer": "Panasonic",
  "battery_model": "CR2032",
  "chemistry": "Li/MnO2",
  "axis_type": "time_vs_voltage",
  "x_unit": "h",
  "y_unit": "V",
  "nominal_voltage_v": 3.0,
  "rated_capacity_mah": 225.0,
  "cutoff_voltage_v": 2.0,
  "temperature_c": 20.0,
  "load_description": "15 kΩ continuous",
  "source": "In-house lab bench test",
  "source_url": "",
  "revision": "1.0",
  "verification_status": "user_measured",
  "is_generic": false,
  "test_conditions": "Constant 15 kΩ load, 20°C ambient",
  "notes": "Sample measurement",
  "points": [
    {"x": 0.0, "voltage": 3.05},
    {"x": 500.0, "voltage": 2.88},
    {"x": 1000.0, "voltage": 2.00}
  ]
}
```

## CSV Format Example

Optional `# key: value` metadata comment lines precede the header row.

```csv
# profile_id: example_cr2032_capacity
# name: Custom CR2032 Capacity Curve
# manufacturer: Energizer
# battery_model: CR2032
# axis_type: capacity_vs_voltage
# x_unit: mAh
# y_unit: V
# rated_capacity_mah: 235.0
# cutoff_voltage_v: 2.0
# temperature_c: 21.0
# source: Digitized from Energizer CR2032 datasheet
# verification_status: verified_datasheet
capacity_mah,voltage_v
0.0,3.10
50.0,2.92
235.0,2.00
```

## Validation Rules

Files are rejected when:
- Fewer than 2 data points exist.
- Any value is missing, blank, non-numeric, `NaN`, or infinite.
- Voltage is `<= 0 V` or `> 10 V`.
- X-axis values are duplicated or non-monotonic.
- SOC values fall outside `[0%, 100%]`.
- Units or `axis_type` are unsupported.
- Extrapolation outside the profile range is attempted without explicit user opt-in.
