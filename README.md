# mqtt2modbus
Convert MQTT messages to ModBus for light control, and poll Modbus boards
(status, DS18B20 thermometers, SHT30) into MQTT.

Per-instance config lives in `~/config/mqtt2modbus/<name>.yaml`:

```yaml
port:
  path: /dev/serial/by-id/...
  timeout: 0.1
  baudrate: 115200
units: [101]        # unit IDs to poll
n_thermometers: 8   # optional: DS18B20 slots to poll per unit (default 2)
sht30_units: [101]  # optional: units carrying an SHT30 (input registers 40/41)
io:                 # optional: IO pins to read out, per unit
  101: [0, 1, 2, 3] # pin n is discrete input 30 + n, so pins 0-3 are 30-33
  102: [0]
```

Names live next to it in `~/config/`: `therm_names.yaml` maps a DS18B20 ROM
address to a name, the optional `io_names.yaml` maps unit and pin to a name
(an unnamed pin is published as `io<pin>`):

```yaml
101:
  0: door
  1: window
```

Published topics: `modbus/status`, `modbus/thermometer`, `modbus/sht30`
(`temperature` in deg C, `humidity` in %RH), `modbus/io` (`pin`, `name` and
`state` 0/1, one message per pin).
