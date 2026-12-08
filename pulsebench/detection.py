"""Rising-edge detector with hysteresis and a short refractory window."""
from .format import REFRACTORY_SAMPLES, THRESHOLD_HIGH, THRESHOLD_LOW


class Detector:
    def __init__(
        self,
        high=THRESHOLD_HIGH,
        low=THRESHOLD_LOW,
        refractory=REFRACTORY_SAMPLES,
    ):
        self.high = high
        self.low = low
        self.refractory = refractory
        self._armed = True
        self._cooldown = 0

    def scan(self, samples, base_index, out):
        """Append absolute sample indices of rising edges to out."""
        armed = self._armed
        cooldown = self._cooldown
        for k, value in enumerate(samples):
            if cooldown:
                cooldown -= 1
                continue
            if armed:
                if value >= self.high:
                    out.append(base_index + k)
                    armed = False
                    cooldown = self.refractory
            elif value <= self.low:
                armed = True
        self._armed = armed
        self._cooldown = cooldown
        return out
