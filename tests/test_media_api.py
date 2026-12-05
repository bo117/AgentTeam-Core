"""方舟媒体接口的自测：**同一次提交不能变成两笔费用**。

这条性质比「接口通不通」重要得多：生成一次是要花钱的，重试、双击、网络超时重放
都可能让同一件事提交两遍。所以这里用一个假渲染器，数它被调用了几次。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wda import media_api  # noqa: E402
from wda.media_gen import RenderResult  # noqa: E402


class FakeRenderer:
    """记调用次数，回一个固定成功结果。"""

    def __init__(self, *, ok: bool = True, url: str = "https://example.com/a.png") -> None:
        self.calls: list[tuple[str, str]] = []
        self.ok = ok
        self.url = url

    def ready(self, kind: str) -> bool:
        return True

    def generate_image(self, prompt: str) -> RenderResult:
        self.calls.append(("image", prompt))
        return RenderResult(ok=self.ok, status="succeeded" if self.ok else "failed",
                            url=self.url, error="" if self.ok else "上游拒绝了")

    def create_video(self, prompt: str) -> RenderResult:
        self.calls.append(("video", prompt))
        return RenderResult(ok=self.ok, status="queued" if self.ok else "failed",
                            task_id="task-1" if self.ok else "")


@pytest.fixture()
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[media_api.MediaService, FakeRenderer]:
    fake = FakeRenderer()
    monkeypatch.setattr(media_api, "_renderer", lambda: fake)
    return media_api.MediaService(directory=tmp_path / "媒体任务"), fake


def test_same_request_id_only_pays_once(service, ) -> None:
    svc, fake = service
    first = asyncio.run(svc.submit("image", "local:u", "req-1", "一只猫"))
    assert first[0] == 200 and first[1]["ok"] is True
    assert first[1]["url"] == "https://example.com/a.png"
    assert len(fake.calls) == 1

    again = asyncio.run(svc.submit("image", "local:u", "req-1", "一只猫"))
    assert again[0] == 200 and again[1]["url"] == first[1]["url"]
    assert len(fake.calls) == 1, "同一个请求号重复提交，不能真的再生成一次"


def test_same_request_id_with_other_prompt_is_rejected(service) -> None:
    svc, fake = service
    asyncio.run(svc.submit("image", "local:u", "req-2", "一只猫"))
    conflict = asyncio.run(svc.submit("image", "local:u", "req-2", "一只狗"))
    assert conflict[0] == 409
    assert len(fake.calls) == 1, "内容变了也不能悄悄再花一笔"


def test_owner_is_part_of_the_key(service) -> None:
    svc, fake = service
    asyncio.run(svc.submit("image", "local:a", "req-3", "一只猫"))
    other = asyncio.run(svc.submit("image", "local:b", "req-3", "一只猫"))
    assert other[0] == 200
    assert len(fake.calls) == 2, "不同的人用同一个请求号，各算各的"


@pytest.mark.parametrize("bad, code", [
    ("", 400),                    # 请求号为空
    ("有空格 的", 400),            # 请求号非法字符
    ("x" * 200, 400),             # 太长
])
def test_invalid_request_id(service, bad, code) -> None:
    svc, fake = service
    result = asyncio.run(svc.submit("image", "local:u", bad, "一只猫"))
    assert result[0] == code
    assert not fake.calls


def test_blank_or_huge_prompt_rejected(service) -> None:
    svc, fake = service
    assert asyncio.run(svc.submit("image", "local:u", "req-4", "   "))[0] == 400
    assert asyncio.run(svc.submit("image", "local:u", "req-5", "x" * 8001))[0] == 400
    assert not fake.calls


def test_missing_owner_asks_for_identity(service) -> None:
    svc, fake = service
    assert asyncio.run(svc.submit("image", "", "req-6", "一只猫"))[0] == 428
    assert not fake.calls


def test_failed_submission_is_recorded_not_retried(service) -> None:
    svc, fake = service
    fake.ok = False
    first = asyncio.run(svc.submit("image", "local:u", "req-7", "一只猫"))
    assert first[0] in (410, 422)
    again = asyncio.run(svc.submit("image", "local:u", "req-7", "一只猫"))
    assert again[0] in (410, 422)
    assert len(fake.calls) == 1, "失败了也不能被自动重试成第二笔"


def test_video_submission_returns_task_id(service) -> None:
    svc, fake = service
    result = asyncio.run(svc.submit("video", "local:u", "req-8", "一段海面"))
    assert result[0] == 200 and result[1]["status"] == "queued"
    assert result[1]["task_id"] == "task-1"
