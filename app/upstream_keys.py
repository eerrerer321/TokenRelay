"""同一個上游的多把 API key 共用池。

每位使用者在每個上游固定用同一把 key（上游的提示快取跟著帳號走，換 key 快取就沒了）：
- 24 小時內有用過就一直沿用；超過 24 小時沒用，下次重新分配給「目前使用者最少」的 key。
- 只有上游拒絕這把 key（驗證失敗、額度或流量受限）才換下一把，換了之後就固定在新的那把。

存在記憶體裡，只適用單一程序（跟同時請求數上限一樣）。分配結果另外存成本機檔案，重啟後才能沿用；
檔案裡只有使用者 ID、key 的雜湊與時間，沒有 key 本身。
"""

import json
import logging
import os
import time
from pathlib import Path

from app.config import UpstreamConfig
from app.security import sha256_hex

log = logging.getLogger("relay.upstream_keys")

STICKY_SECONDS = 24 * 3600
SAVE_INTERVAL_SECONDS = 600  # 只更新「最後使用時間」時不必每個請求都寫檔
AUTH_REJECTED = frozenset({401, 402, 403})  # key 失效、沒有訂閱、餘額不足
KEY_REJECTED = AUTH_REJECTED | {429}  # 上游在開始處理前就拒絕，不會收費，可以安全地換 key 重送
AUTH_COOLDOWN_SECONDS = 600
LIMIT_COOLDOWN_SECONDS = 60  # 上游沒說多久後再試時用這個
MAX_COOLDOWN_SECONDS = STICKY_SECONDS
FREE_PAUSE_SECONDS = 600  # 免費上游不能用、又沒說多久後再試：太快回頭試會在免費和付費之間來回，兩邊快取都留不住


def fingerprint(key: str) -> str:
    return sha256_hex(key)[:16]


def retry_after_seconds(value: str | None, default: int = LIMIT_COOLDOWN_SECONDS) -> int:
    text = (value or "").strip()
    if not (text.isascii() and text.isdigit()):  # 也可能是日期格式，當作沒說
        return default
    return max(1, int(text[:9])) if int(text[:9]) < MAX_COOLDOWN_SECONDS else MAX_COOLDOWN_SECONDS


class UpstreamKeyPool:
    def __init__(self, path: Path, now=time.time):
        self._path = path
        self._now = now
        # (上游名稱, 使用者 ID) → [key 指紋, 最後使用時間]
        self._bindings: dict[tuple[str, int], list] = {}
        self._cooldowns: dict[tuple[str, str], float] = {}  # (上游名稱, key 指紋) → 幾點前先不要用
        self._paused: dict[str, float] = {}  # 免費上游名稱 → 幾點前直接走付費上游
        self._saved_at = 0.0
        self._load()

    def pick(self, upstream: UpstreamConfig, user_id: int, tried: frozenset[str] = frozenset()) -> str | None:
        """這次要用哪把 key。tried = 這個請求已經被拒絕過的 key；都試過了就回 None。"""
        keys = upstream.keys
        if len(keys) == 1:
            return None if keys[0] in tried else keys[0]
        now = self._now()
        by_fp = {fingerprint(key): key for key in keys}
        slot = (upstream.name, user_id)
        bound = self._bindings.get(slot)
        if bound and (bound[0] not in by_fp or now - bound[1] >= STICKY_SECONDS):  # key 已從設定檔拿掉，或太久沒用
            bound = None
        if bound and by_fp[bound[0]] not in tried and not self._cooling(upstream.name, bound[0], now):
            bound[1] = now
            self._save(now)
            return by_fp[bound[0]]

        usable = [fp for fp, key in by_fp.items() if key not in tried and not self._cooling(upstream.name, fp, now)]
        if not usable:
            if tried:
                return None
            # 全部都在休息：挑最快恢復的試一次，不要因為自己的紀錄就直接拒絕使用者
            return by_fp[min(by_fp, key=lambda fp: self._cooldowns[upstream.name, fp])]
        load = dict.fromkeys(by_fp, 0)
        for (name, _), (fp, used_at) in self._bindings.items():
            if name == upstream.name and fp in load and now - used_at < STICKY_SECONDS:
                load[fp] += 1
        chosen = min(usable, key=load.__getitem__)  # 一樣多時照設定檔的順序
        if bound is None or self._cooling(upstream.name, bound[0], now):
            self._bind(upstream, slot, chosen, now)
        return by_fp[chosen]

    def rate_limited(self, upstream: UpstreamConfig, key: str, retry_after: str | None) -> None:
        self._cool(upstream, key, retry_after_seconds(retry_after))

    def accepted(self, upstream: UpstreamConfig, user_id: int, key: str, denied: list[str]) -> None:
        """這把 key 被上游接受。denied = 同一個請求裡先被判定驗證失敗的 key。

        驗證失敗要等到「別把 key 可以」才算數：每把都失敗通常是請求或模型的問題，不是 key 壞了。
        """
        if len(upstream.keys) == 1:
            return
        for bad in denied:
            self._cool(upstream, bad, AUTH_COOLDOWN_SECONDS)
        now = self._now()
        slot = (upstream.name, user_id)
        bound = self._bindings.get(slot)
        # 原本那把還能用就不動：較早送出的請求可能比換 key 的請求更晚回來
        if bound is None or self._cooling(upstream.name, bound[0], now):
            self._bind(upstream, slot, fingerprint(key), now)

    def pause(self, name: str, retry_after: str | None = None) -> None:
        """免費上游整個先休息（額度跟著站方帳號走，對所有使用者都一樣）。"""
        seconds = retry_after_seconds(retry_after, FREE_PAUSE_SECONDS)
        until = self._now() + seconds
        if until <= self._paused.get(name, 0):  # 較晚回來的錯誤不能縮短原本的休息時間
            return
        self._paused[name] = until
        log.warning("免費上游 %s 暫時不能用，%s 秒內直接走付費上游", name, seconds)

    def paused(self, name: str) -> bool:
        return self._paused.get(name, 0) > self._now()

    def _cooling(self, name: str, fp: str, now: float) -> bool:
        return self._cooldowns.get((name, fp), 0) > now

    def _cool(self, upstream: UpstreamConfig, key: str, seconds: int) -> None:
        if len(upstream.keys) == 1:
            return
        slot, until = (upstream.name, fingerprint(key)), self._now() + seconds
        if until <= self._cooldowns.get(slot, 0):  # 較晚回來的錯誤不能縮短原本的休息時間
            return
        self._cooldowns[slot] = until
        log.warning("上游 %s 的 %s 被拒絕，%s 秒內先改用其他 key", upstream.name, upstream.key_label(key), seconds)

    def _bind(self, upstream: UpstreamConfig, slot: tuple[str, int], fp: str, now: float) -> None:
        old = self._bindings.get(slot)
        self._bindings[slot] = [fp, now]
        if old is None or old[0] != fp:
            label = next(upstream.key_label(key) for key in upstream.keys if fingerprint(key) == fp)
            log.info("使用者 #%s 在上游 %s 改用 %s", slot[1], slot[0], label)
            self._save(now, force=True)

    def _load(self) -> None:
        try:
            rows = json.loads(self._path.read_text(encoding="utf-8"))
            self._bindings = {(str(name), int(user_id)): [str(fp), float(used_at)]
                              for name, user_id, fp, used_at in rows}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            log.warning("讀不到上游 key 的分配紀錄，重新分配（快取可能要重新累積）")

    def _save(self, now: float, *, force: bool = False) -> None:
        if not force and now - self._saved_at < SAVE_INTERVAL_SECONDS:
            return
        self._saved_at = now
        self._bindings = {slot: b for slot, b in self._bindings.items() if now - b[1] < STICKY_SECONDS}
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp.write_text(json.dumps([[*slot, *b] for slot, b in self._bindings.items()]), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:  # 只影響重啟後的快取，不能讓使用者的請求失敗
            log.warning("上游 key 的分配紀錄寫入失敗，重啟後會重新分配", exc_info=True)
