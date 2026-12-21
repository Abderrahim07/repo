"""
bridges.py — Connexion entre le simulateur et le calculateur testé (DUT).

  VirtualBridge    : bus en mémoire, temps virtuel (le plus rapide, déterministe ;
                     adapté au cloud / ECS Fargate où SocketCAN n'existe pas).
  StdioBridge      : lance le firmware SIL comme sous-processus et échange les trames
                     en JSON-lines sur stdin/stdout, en pas-à-pas (lockstep).
  PythonCanBridge  : vrai bus via python-can (socketcan/vcan, Vector, PEAK, Kvaser…),
                     temps réel — pour un banc HIL ou un PC de test.
"""
from __future__ import annotations

import json
import queue
import subprocess
import threading
from dataclasses import dataclass


@dataclass
class Frame:
    t: float            # secondes
    can_id: int
    data: bytes
    extended: bool = False
    fd: bool = False
    brs: bool = False
    direction: str = "Tx"   # Tx = émis par la plateforme, Rx = reçu du DUT

    def to_json(self) -> str:
        return json.dumps({"t": round(self.t, 6), "id": self.can_id, "ext": self.extended,
                           "fd": self.fd, "brs": self.brs, "data": self.data.hex().upper()})


class Bridge:
    realtime = False

    def open(self):  # noqa: D401
        pass

    def send(self, frame: Frame):
        raise NotImplementedError

    def send_cam(self, path: str):
        """Annonce au DUT une nouvelle image caméra (fichier brut). Sans effet si le DUT n'a pas d'entrée image."""

    def step(self, t: float) -> list[Frame]:
        """Appelé régulièrement avec le temps courant ; retourne les trames reçues du DUT."""
        return []

    def close(self):
        pass


class VirtualBridge(Bridge):
    """Aucun DUT réel : les trames sont seulement journalisées.
    Un 'responder' optionnel (callable) peut imiter le DUT pour les tests de la plateforme."""

    def __init__(self, responder=None):
        self.responder = responder
        self._rx: list[Frame] = []

    def send(self, frame: Frame):
        if self.responder:
            self._rx.extend(self.responder(frame) or [])

    def step(self, t: float) -> list[Frame]:
        out, self._rx = [f for f in self._rx if f.t <= t], [f for f in self._rx if f.t > t]
        return out


class StdioBridge(Bridge):
    """Contrat avec le wrapper du firmware (RTE/BSW stub), une ligne JSON par événement :

      plateforme -> firmware (stdin) :
        {"t":0.010000,"id":134,"ext":false,"fd":true,"brs":true,"data":"BC07C5610C000000"}
        {"tick":0.010000}                      <- « avance ton horloge jusqu'à t »
      firmware -> plateforme (stdout) :
        {"t":0.012000,"id":518,"ext":false,"fd":true,"brs":true,"data":"..."}   <- trames émises par le DUT
        {"tock":0.010000}                      <- « j'ai fini le pas t »
    Toute autre ligne de stdout est journalisée comme log du firmware.
    """

    def __init__(self, command: list[str] | str, tick_timeout_s: float = 5.0):
        self.command = command
        self.tick_timeout_s = tick_timeout_s
        self.proc = None
        self.lines: queue.Queue = queue.Queue()
        self.fw_log: list[str] = []

    def open(self):
        self.proc = subprocess.Popen(self.command, shell=isinstance(self.command, str),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, bufsize=1)
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.proc.stdout:
            self.lines.put(line.rstrip("\n"))
        self.lines.put(None)

    def _write(self, s: str):
        try:
            self.proc.stdin.write(s + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

    def send(self, frame: Frame):
        self._write(frame.to_json())

    def send_cam(self, path: str):
        self._write(json.dumps({"cam": path}))

    def step(self, t: float) -> list[Frame]:
        self._write(json.dumps({"tick": round(t, 6)}))
        out = []
        while True:
            try:
                line = self.lines.get(timeout=self.tick_timeout_s)
            except queue.Empty:
                self.fw_log.append(f"[t={t:.3f}] pas de 'tock' du firmware (timeout)")
                return out
            if line is None:
                return out
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                self.fw_log.append(line)
                continue
            if "tock" in obj:
                return out
            if "id" in obj:
                out.append(Frame(t=float(obj.get("t", t)), can_id=int(obj["id"]),
                                 data=bytes.fromhex(obj.get("data", "")), extended=bool(obj.get("ext")),
                                 fd=bool(obj.get("fd")), brs=bool(obj.get("brs")), direction="Rx"))
            else:
                self.fw_log.append(line)

    def close(self):
        if self.proc:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=3)
            except Exception:
                self.proc.kill()


class PythonCanBridge(Bridge):
    realtime = True

    def __init__(self, interface: str = "socketcan", channel: str = "vcan0", fd: bool = True,
                 bitrate: int | None = None, data_bitrate: int | None = None):
        self.kw = dict(interface=interface, channel=channel, fd=fd)
        if bitrate:
            self.kw["bitrate"] = bitrate
        if data_bitrate:
            self.kw["data_bitrate"] = data_bitrate
        self.bus = None
        self.t0 = None

    def open(self):
        import can  # import tardif : python-can n'est requis que pour ce mode
        self.can = can
        self.bus = can.Bus(**self.kw)

    def send(self, frame: Frame):
        msg = self.can.Message(arbitration_id=frame.can_id, data=frame.data, is_extended_id=frame.extended,
                               is_fd=frame.fd, bitrate_switch=frame.brs)
        self.bus.send(msg)

    def step(self, t: float) -> list[Frame]:
        out = []
        while True:
            m = self.bus.recv(timeout=0)
            if m is None:
                return out
            out.append(Frame(t=t, can_id=m.arbitration_id, data=bytes(m.data), extended=m.is_extended_id,
                             fd=m.is_fd, brs=m.bitrate_switch, direction="Rx"))

    def close(self):
        if self.bus:
            self.bus.shutdown()
