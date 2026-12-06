"""
指数退避限流器的退避、重置与日志级别回归。
"""

from unittest.mock import Mock

import pytest

from app.runtime import rate


def test_exponential_backoff_grows_to_cap_and_resets(monkeypatch):
    """
    每次触发限流按倍数延长等待且不超过上限，成功后恢复基础等待。
    """
    now = [1000.0]
    monkeypatch.setattr(rate.time, "time", lambda: now[0])
    logger = Mock()
    monkeypatch.setattr(rate, "logger", logger)
    limiter = rate.ExponentialBackoffRateLimiter(base_wait=10, max_wait=25, source="站点")

    limiter.trigger_limit()
    assert limiter.can_call()[0] is False
    limiter.trigger_limit()
    limiter.trigger_limit()
    assert limiter.current_wait == 25
    assert logger.warning.call_count == 3

    now[0] += 100
    assert limiter.can_call() == (True, "")
    limiter.reset()
    assert (limiter.next_allowed_time, limiter.current_wait) == (0.0, 10)
    assert "重置限流等待时间" in logger.info.call_args.args[0]

    logger.info.reset_mock()
    limiter.reset()
    logger.info.assert_not_called()


@pytest.mark.parametrize("enabled", [True, False])
def test_unknown_log_level_falls_back_to_info(monkeypatch, enabled):
    """
    非法日志级别回退为 info，关闭日志时不输出。
    """
    logger = Mock(spec=["info"])
    monkeypatch.setattr(rate, "logger", logger)
    limiter = rate.ExponentialBackoffRateLimiter(source="站点", enable_logging=enabled)

    limiter.log("verbose", "消息")

    assert logger.info.called is enabled
