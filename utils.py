from dataclasses import dataclass
from enum import Enum, auto
from typing import Callable
from pathlib import Path
from functools import total_ordering
import yaml

CONFIG_DIR = Path.home() / 'config'

def to_int16(reg):
	"""Reinterpret an unsigned 16-bit Modbus register as a signed int16."""
	return reg - 0x10000 if reg >= 0x8000 else reg

class ModbusFunc(Enum):
	READ_HOLDING = auto()
	READ_INPUT = auto()
	READ_DISCRETE = auto()
	SET_HOLDING = auto()


@dataclass
@total_ordering
class ModbusMsg(object):
	func: ModbusFunc
	unit: int
	reg: int
	val: int = None
	nregs: int = 0
	priority: int = 10

	def __lt__(self,other):
		return self.priority < other.priority

@dataclass
class ModbusMsgBlock(object):
	msgs: list
	callback: Callable[[int,list],None]
	priority: int = 10

	def __lt__(self,other):
		return self.priority < other.priority

@dataclass
class ModuleStatus(object):
	status: int
	uptime: int
	vin: float
	iin: float
	v3v3: int
	int_temp: float

	@classmethod
	def from_regs(cls,regs):
		return cls(vin = regs[0][0] / 1000, iin = regs[0][1], v3v3 = regs[0][2], int_temp = regs[0][3], status = regs[1][0], uptime = regs[1][1])

	def __str__(self):
		return f"Status: {self.status}, uptime[~s]: {self.uptime}, V_in[V]: {self.vin}, I_in[mA]: {self.iin}, 3V3[mV]: {self.v3v3}, internal temp[deg C]: {self.int_temp}"

	def to_dict(self):
		return {"status": self.status, "uptime": self.uptime, "vin": self.vin, "iin": self.iin, "v3v3": self.v3v3, "int_temp": self.int_temp}

@dataclass
class ThermometerData(object):
	address: str
	temperature: float
	name: str

	@classmethod
	def from_regs(cls,regs,namedict):
		if len(regs) != 5:
			return None
		address = "".join([f"{i:04x}" for i in regs[:4]])
		if address in namedict:
			name = namedict[address]
		else:
			name = address
		temperature = to_int16(regs[4])/100
		return cls(address = address, temperature = temperature, name = name)
	def __str__(self):
		return f"Thermometer: address: {self.address}, temperature [deg C]: {self.temperature}"
	def to_dict(self):
		return {"address": self.address, "temperature": self.temperature, "name": self.name}

@dataclass
class SHT30Data(object):
	temperature: float
	humidity: float

	@classmethod
	def from_regs(cls,regs):
		if len(regs) != 2:
			return None
		return cls(temperature = to_int16(regs[0])/100, humidity = regs[1]/100)
	def __str__(self):
		return f"SHT30: temperature [deg C]: {self.temperature}, humidity [%RH]: {self.humidity}"
	def to_dict(self):
		return {"temperature": self.temperature, "humidity": self.humidity}

@dataclass
class IOData(object):
	pin: int
	state: int
	name: str

	@classmethod
	def from_regs(cls,pin,regs,names):
		if len(regs) != 1:
			return None
		return cls(pin = pin, state = regs[0], name = names.get(pin, f"io{pin}"))
	def __str__(self):
		return f"IO: pin: {self.pin}, name: {self.name}, state: {self.state}"
	def to_dict(self):
		return {"pin": self.pin, "name": self.name, "state": self.state}

def load_config(filename,subpath="",config_dir=None):
	if config_dir is None:
		config_dir = CONFIG_DIR
	basedir = Path(config_dir) / subpath
	filename = Path(filename)
	if filename.suffix == '':
		filename = filename.with_suffix('.yaml')
	with open(basedir/filename) as f:
		data = yaml.safe_load(f)
		return data
