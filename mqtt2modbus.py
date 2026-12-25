#!/usr/bin/env python3

import logging
from queue import PriorityQueue
import threading
import time
import json
import sys
import os
import signal
import click
import systemd.daemon as sysd

from pymodbus.client import ModbusSerialClient as ModbusClient
from pymodbus.exceptions import ModbusException

import paho.mqtt.client as mqtt_client
from paho.mqtt.enums import CallbackAPIVersion
from utils import ModbusFunc, ModbusMsg, ModbusMsgBlock, ModuleStatus, ThermometerData, SHT30Data, IOData, load_config

def _log_uncaught(atype, value, tb):
	logger.error(f"Uncaught exception: {str(atype)} : {value}", exc_info=(atype, value, tb))
	os.kill(os.getpid(), signal.SIGKILL)


def _handle_uncaught(type, value, tb):
	_log_uncaught(type, value, tb)

def _handle_uncaught_th(args):
	_log_uncaught(args.exc_type, args.exc_value, args.exc_traceback)

# Setup exception handling
# add sys.excepthook to handle exceptions raised in the main thread
sys.excepthook = _handle_uncaught
# add threading excepthook to handle exceptions raised in threads started as Thread.run
threading.excepthook = _handle_uncaught_th

# IO pins are discrete inputs 30 to 33, one pin per address.
IO_BASE_REG = 30
N_IO_PINS = 4

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mqtt2modbus")

def on_connect(client, userdara, flags, rc, properties):
	logger.info(f"Connected to MQTT with result {rc}")
	client.subscribe('modbus/#')

def on_message(client, userdata, msg):
	top = msg.topic.split("/")[1:]
	
	if top[0] == "led":
		led_message(top[1:],userdata,msg)

def led_message(topic, userdata, msg):
	unit = int(topic[0])
	#print(f"{unit=}")
	if topic[1] == 'set':
		msg = ModbusMsg(unit=unit, func=ModbusFunc.SET_HOLDING, reg = 0, val =int(msg.payload),priority=5)
		if topic[2] == 'pwm0':
			msg.reg = 10
			mqtt_queue.put(msg)
		elif topic[2] == 'pwm1':
			msg.reg = 11
			mqtt_queue.put(msg)
		elif topic[2] == 'pwm2':
			msg.reg = 12
			mqtt_queue.put(msg)
	if topic[1] == 'get':
		pass

def send_modbus_message(msg:ModbusMsg):
	is_block = isinstance(msg, ModbusMsgBlock)
	unit = msg.msgs[0].unit if is_block else msg.unit
	# While a unit is unavailable only the status block is sent, as a probe;
	# the other polls would just burn the bus timeout.
	if is_block and unit in unavailable_units and msg.callback is not publish_status_regs:
		return
	logger.info(f"Sending meesage {msg}")
	start = time.time()
	try:
		_execute_modbus_message(msg)
	except ModbusException as e:
		# No response (or a broken one): skip this unit and carry on with the next.
		logger.warning(f"Unit {unit} is not available, skipping it: {e}")
		unavailable_units.add(unit)
		return
	if unit in unavailable_units:
		logger.info(f"Unit {unit} is available again")
		unavailable_units.discard(unit)
	logger.info(f"Took {time.time()-start:.2} seconds")

def _checked(rq):
	# Older pymodbus returns the IO exception instead of raising it.
	if isinstance(rq, ModbusException):
		raise rq
	return rq

def _execute_modbus_message(msg):
	if isinstance(msg, ModbusMsg):
		if msg.func == ModbusFunc.SET_HOLDING:
			_checked(client.write_registers(msg.reg, [msg.val], device_id=msg.unit))

	if isinstance(msg, ModbusMsgBlock):
		resps = []
		for m in msg.msgs:
			if m.func == ModbusFunc.READ_HOLDING:
				rq = _checked(client.read_holding_registers(m.reg, count=m.nregs, device_id=m.unit))
				resps.append(rq.registers)
			if m.func == ModbusFunc.READ_INPUT:
				rq = _checked(client.read_input_registers(m.reg, count=m.nregs, device_id=m.unit))
				resps.append(rq.registers)
			if m.func == ModbusFunc.READ_DISCRETE:
				rq = _checked(client.read_discrete_inputs(m.reg, count=m.nregs, device_id=m.unit))
				# The bits come padded to whole bytes; an exception response gives none.
				resps.append([] if rq.isError() else [int(bit) for bit in rq.bits[:m.nregs]])
			if m.func == ModbusFunc.SET_HOLDING:
				rq = _checked(client.write_registers(m.reg, [m.val], device_id=m.unit))
				resps.append(rq.registers)
		logger.info(f"Unit: {m.unit}, responses: {resps}")
		msg.callback(m.unit,resps)

def publish_status_regs(unit,resp):
	status = ModuleStatus.from_regs(resp)
	msg = {"id": "modbus", "type": "status", "unit": unit, "timestamp": time.time()} | status.to_dict()
	mqtt.publish("modbus/status", json.dumps(msg))
	logger.debug((unit,status))

def publish_thermometer(unit,resps):
	for resp in resps:
		data = ThermometerData.from_regs(resp,therm_names)
		if data is None:
			# Empty or stale slot (exception 02 -> empty register list).
			continue
		msg = {"id": "modbus", "type": "thermometer", "unit": unit, "timestamp": time.time()} | data.to_dict()
		mqtt.publish("modbus/thermometer", json.dumps(msg))
		logger.debug((unit,data))



def publish_sht30(unit,resps):
	data = SHT30Data.from_regs(resps[0])
	if data is None:
		# Firmware answers exception 02 when the reading is stale (sensor unplugged or I2C fault).
		if unit not in sht30_stale:
			logger.warning(f"Unit {unit}: SHT30 reading not available (stale or missing)")
			sht30_stale.add(unit)
		return
	if unit in sht30_stale:
		logger.info(f"Unit {unit}: SHT30 reading available again")
		sht30_stale.discard(unit)
	msg = {"id": "modbus", "type": "sht30", "unit": unit, "timestamp": time.time()} | data.to_dict()
	mqtt.publish("modbus/sht30", json.dumps(msg))
	logger.debug((unit,data))


def publish_io(unit,pins,resps):
	for pin,resp in zip(pins,resps):
		data = IOData.from_regs(pin,resp,io_names.get(unit,{}))
		if data is None:
			# Pin not mapped by the firmware (exception 02 -> empty list).
			continue
		msg = {"id": "modbus", "type": "io", "unit": unit, "timestamp": time.time()} | data.to_dict()
		mqtt.publish("modbus/io", json.dumps(msg))
		logger.debug((unit,data))


def read_status_regs():
	threading.Timer(1,read_status_regs).start()
	# Unavailable units cost a full bus timeout each, so a cycle may take
	# longer than the period; do not pile up polls behind an unfinished one.
	if mqtt_queue.unfinished_tasks:
		logger.debug("Previous poll cycle not finished, skipping this one")
		return
	for unit in UNITS:
		msgs = []
		msgs.append(ModbusMsg(unit=unit, func=ModbusFunc.READ_INPUT, reg = 5, nregs=4))
		msgs.append(ModbusMsg(unit=unit, func=ModbusFunc.READ_HOLDING, reg = 1, nregs=2))
		mqtt_queue.put(ModbusMsgBlock(msgs=msgs, callback=publish_status_regs))
		# One 5-register read per thermometer slot (200 + 5*n). Each slot is
		# read separately because the firmware answers exception 02 for an
		# empty/stale slot and a multi-register read would fail as a whole.
		msgs = [ModbusMsg(unit=unit, func=ModbusFunc.READ_INPUT, reg = 200 + 5*n, nregs=5)
				for n in range(N_THERMOMETERS)]
		mqtt_queue.put(ModbusMsgBlock(msgs=msgs, callback=publish_thermometer))
		if unit in SHT30_UNITS:
			msgs = [ModbusMsg(unit=unit, func=ModbusFunc.READ_INPUT, reg = 40, nregs=2)]
			mqtt_queue.put(ModbusMsgBlock(msgs=msgs, callback=publish_sht30))
		pins = IO_PINS.get(unit)
		if pins:
			# One read per pin, so an unmapped pin does not fail the others.
			msgs = [ModbusMsg(unit=unit, func=ModbusFunc.READ_DISCRETE, reg = IO_BASE_REG + pin, nregs=1)
					for pin in pins]
			mqtt_queue.put(ModbusMsgBlock(msgs=msgs,
				callback=lambda unit,resps,pins=pins: publish_io(unit,pins,resps)))

@click.command()
@click.option('--config', default="default", type=str, help="Config file to use")
@click.option('--config_dir', type=str, default=None, help="Base directory for config files")
def main(config, config_dir):
	global UNITS
	global N_THERMOMETERS
	global SHT30_UNITS
	global IO_PINS
	global io_names
	global sht30_stale
	global unavailable_units
	global mqtt
	global mqtt_queue
	global client
	global therm_names


	logger.info("Starting up...")

	cfg = load_config(config,subpath="mqtt2modbus",config_dir=config_dir)
	UNITS = cfg["units"]
	# Thermometer slots to poll per unit (5 input registers each from 200).
	# Old 1-Wire firmware and the LED boards expose 2, the 8-sensor firmware 8.
	N_THERMOMETERS = int(cfg.get("n_thermometers", 2))
	# Units carrying an SHT30 (input registers 40/41); optional, defaults to none.
	SHT30_UNITS = cfg.get("sht30_units", []) or []
	# IO pins to read per unit: {unit: [pin, ...]}, pin n is discrete input 30 + n.
	# Optional; units not listed have no IO read out.
	IO_PINS = {int(unit): [int(pin) for pin in pins]
			for unit, pins in (cfg.get("io") or {}).items()}
	for unit, pins in IO_PINS.items():
		bad = [pin for pin in pins if not 0 <= pin < N_IO_PINS]
		if bad:
			raise click.UsageError(f"Config: unit {unit} has IO pins {bad} outside 0..{N_IO_PINS-1}")
	sht30_stale = set()
	# Units that did not answer the last request sent to them.
	unavailable_units = set()


	therm_names = load_config("therm_names",config_dir=config_dir)
	# YAML parses an all-digit ROM key as an int; lookups use strings.
	therm_names = {str(k): v for k, v in therm_names.items()}

	# Optional names of the IO pins: {unit: {pin: name}}.
	try:
		io_names = load_config("io_names",config_dir=config_dir) or {}
	except FileNotFoundError:
		io_names = {}
	io_names = {int(unit): {int(pin): name for pin, name in (pins or {}).items()}
			for unit, pins in io_names.items()}

	mqtt_queue = PriorityQueue()

	mqtt = mqtt_client.Client(CallbackAPIVersion.VERSION2)
	mqtt.on_connect = on_connect
	mqtt.on_message = on_message

	mqtt.connect("localhost", 1883, keepalive=60)

	mqtt.loop_start()

	client = ModbusClient(
				port=cfg["port"]["path"], 
				timeout=cfg["port"].get("timeout",0.1),
				baudrate=cfg["port"].get("baudrate",115200))
	client.connect()

	threading.Timer(1,read_status_regs).start()

	sysd.notify("READY=1")


	while True:
		msg = mqtt_queue.get()
		logger.info(f"In queue: {mqtt_queue.qsize()}")
		
		send_modbus_message(msg)

		mqtt_queue.task_done()

if __name__ == "__main__":
	main(standalone_mode=False)
