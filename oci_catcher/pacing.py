"""Adaptive AIMD Rate Controller with Random Jitter and Retry-After support.

Synthesizes:
1. AIMD dynamic stepping from Oracle_Cloud_Out_Of_Capacity_Script (automatically accelerates toward
   minimum safe interval when clean, steps up smoothly on HTTP 429).
2. Random jitter from oci-arm-catcher-turbo (avoids synchronized :00 cron collisions).
3. Fast idempotent retry window for network timeouts from oci-arm-catcher.
"""

from __future__ import annotations

import random
from typing import Optional

from oci_catcher.models import RetryCategory, SpeedMode


class AdaptivePacer:
    """Controls inter-AD step stagger and inter-cycle adaptive sleep durations."""

    def __init__(
        self,
        speed_mode: SpeedMode = SpeedMode.ADAPTIVE,
        min_seconds: float = 12.0,
        max_seconds: float = 35.0,
        ad_step_seconds: float = 1.5,
        backoff_429_multiplier: float = 1.45,
        max_backoff_seconds: float = 180.0,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.speed_mode = speed_mode
        self.min_seconds = max(2.0, float(min_seconds))
        self.max_seconds = max(self.min_seconds, float(max_seconds))
        self.ad_step_seconds = max(0.5, float(ad_step_seconds))
        self.backoff_429_multiplier = max(1.15, float(backoff_429_multiplier))
        self.max_backoff_seconds = max(self.max_seconds, float(max_backoff_seconds))
        self._rng = rng or random.SystemRandom()

        # Dynamic AIMD base delay starts near the lower-middle of [min, max]
        self._current_base: float = round(self.min_seconds + (self.max_seconds - self.min_seconds) * 0.35, 2)
        self._dynamic_ad_step: float = self.ad_step_seconds
        self._clean_streak: int = 0
        self._throttle_streak: int = 0

    @property
    def in_cooldown(self) -> bool:
        return self._throttle_streak > 0 or self._current_base > self.max_seconds

    @property
    def current_base_delay(self) -> float:
        return round(self._current_base, 1)

    def apply_mode(self, mode: SpeedMode) -> None:
        """Hot-switch hunting cadence to a named preset."""
        min_s, max_s, ad_step = mode.preset_bounds()
        self.speed_mode = mode
        self.min_seconds = min_s
        self.max_seconds = max_s
        self.ad_step_seconds = ad_step
        self._dynamic_ad_step = ad_step
        self._current_base = round(min_s + (max_s - min_s) * 0.3, 2)
        self._clean_streak = 0
        self._throttle_streak = 0

    def update_bounds(self, min_seconds: float, max_seconds: float, ad_step_seconds: Optional[float] = None) -> None:
        """Hot-update custom min/max cycle bounds (minimum 2s)."""
        if min_seconds < 2.0 or max_seconds < min_seconds:
            raise ValueError("Khoang thoi gian phai thoa man: 2 <= min <= max.")
        self.speed_mode = SpeedMode.CUSTOM
        self.min_seconds = float(min_seconds)
        self.max_seconds = float(max_seconds)
        if ad_step_seconds is not None:
            if ad_step_seconds < 0.3:
                raise ValueError("ad_step_seconds phai >= 0.3 giay.")
            self.ad_step_seconds = float(ad_step_seconds)
            self._dynamic_ad_step = float(ad_step_seconds)
        self.max_backoff_seconds = max(self.max_backoff_seconds, self.max_seconds)
        self._current_base = round(self.min_seconds + (self.max_seconds - self.min_seconds) * 0.3, 2)
        self._clean_streak = 0
        self._throttle_streak = 0

    def next_ad_step_delay(self) -> float:
        """Short jittered stagger between Availability Domains within the same sweep."""
        low = max(0.3, self._dynamic_ad_step * 0.8)
        high = self._dynamic_ad_step * 1.25
        return round(self._rng.uniform(low, high), 2)

    def record_outcome_and_get_delay(
        self,
        category: RetryCategory,
        retry_after: Optional[float] = None,
    ) -> float:
        """Update AIMD rate state from latest OCI response and return next cycle delay in seconds."""
        if category == RetryCategory.NETWORK_ERROR:
            # Fast idempotent resend with SAME opc-retry-token to recover lost responses
            return round(self._rng.uniform(5.0, 10.0), 1)

        if category == RetryCategory.THROTTLED:
            self._clean_streak = 0
            self._throttle_streak = min(self._throttle_streak + 1, 8)

            # Gentle multiplicative step-up (avoids 6-minute freeze on single 429)
            stepped = max(self._current_base * self.backoff_429_multiplier, self.min_seconds + 4.0)
            if retry_after is not None and retry_after > 0:
                stepped = max(stepped, float(retry_after))
            self._current_base = min(stepped, self.max_backoff_seconds)
            self._dynamic_ad_step = min(self.ad_step_seconds * 2.0, 5.0)

            jittered = self._current_base * self._rng.uniform(0.92, 1.12)
            return round(min(jittered, self.max_backoff_seconds), 1)

        # Clean response from OCI API gateway (Out of capacity / 5xx) -> rate bucket accepted us
        self._clean_streak += 1
        if self._throttle_streak > 0:
            self._throttle_streak -= 1

        if self._current_base > self.max_seconds:
            # Fast recovery down from 429 penalty zone back into normal [min, max] band
            self._current_base = max(self.max_seconds, self._current_base * 0.78)
        elif self._clean_streak >= 2:
            # AIMD additive/multiplicative acceleration toward min_seconds
            self._clean_streak = 0
            self._current_base = max(self.min_seconds, self._current_base * 0.92 - 0.4)

        if self._throttle_streak == 0 and self._dynamic_ad_step > self.ad_step_seconds:
            self._dynamic_ad_step = max(self.ad_step_seconds, self._dynamic_ad_step * 0.85)

        if self.speed_mode == SpeedMode.SAFE:
            # Safe mode uses uniform random across full [min_seconds, max_seconds]
            return round(self._rng.uniform(self.min_seconds, self.max_seconds), 1)

        # Jitter +/- 16% around the adaptive base, clamped cleanly
        low = max(self.min_seconds, self._current_base * 0.84)
        high = min(max(self.max_seconds, self._current_base * 1.12), self.max_backoff_seconds)
        if high < low:
            high = low
        return round(self._rng.uniform(low, high), 1)
