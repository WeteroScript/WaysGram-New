#!/usr/bin/env python3
"""Вотчер TON-депозитов WaysGram.

Опрашивает toncenter по адресу сервисного кошелька и пересылает найденные
входящие переводы в ``POST /api/internal/ton/deposits``. Состояние не хранится:
повторная обработка безопасна, потому что сервер принимает только новый
``tx_hash`` (``ton_deposits.tx_hash`` уникален).

Пример запуска (отдельным процессом или из cron/systemd timer):

    WAYSGRAM_TON_ADDRESS=UQ... \
    WAYSGRAM_TON_WATCHER_SECRET=... \
    WAYSGRAM_SERVER_URL=https://api.example.com \
    python3 scripts/ton_watcher.py --interval 20

Переменные окружения:

* ``WAYSGRAM_TON_ADDRESS`` — адрес сервисного кошелька (обязательно);
* ``WAYSGRAM_TON_WATCHER_SECRET`` — тот же секрет, что в окружении сервера;
* ``WAYSGRAM_SERVER_URL`` — базовый URL API WaysGram;
* ``TONCENTER_URL`` — по умолчанию ``https://toncenter.com/api/v3``
  (можно подставить свой toncenter с API-ключом в ``TONCENTER_API_KEY``).

Скрипт ничего не подписывает и не выводит деньги: приём TON — это только
пополнение звёзд. Вывод обслуживает отдельная очередь ``ton_payouts``.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import re
import os
import sys
import time

import httpx

def raw_address(address: str) -> str:
    if re.fullmatch(r"-?\d+:[0-9a-fA-F]{64}", address):
        workchain, account = address.split(":", 1)
        return f"{int(workchain)}:{account.lower()}"
    decoded = base64.b64decode(address, altchars=b"-_", validate=True)
    if len(decoded) != 36 or binascii.crc_hqx(decoded[:-2], 0) != int.from_bytes(decoded[-2:], "big"):
        raise ValueError("Invalid TON wallet address")
    workchain = int.from_bytes(decoded[1:2], "big", signed=True)
    return f"{workchain}:{decoded[2:34].hex()}"


def incoming_transfers(payload: dict, address: str) -> list[dict]:
    """Accept successful inbound transactions indexed in a masterchain block."""
    result = []
    for tx in payload.get("transactions") or []:
        description = tx.get("description") or {}
        in_msg = tx.get("in_msg") or {}
        seqno = tx.get("mc_block_seqno")
        if (type(seqno) is not int or seqno <= 0 or tx.get("emulated")
                or description.get("aborted") is not False or description.get("bounce")
                or in_msg.get("bounced") is not False or not in_msg.get("source")):
            continue
        if (tx.get("account") or "").lower() != address or (in_msg.get("destination") or "").lower() != address:
            continue
        decoded = (in_msg.get("message_content") or {}).get("decoded") or {}
        comment = decoded.get("comment")
        if not isinstance(comment, str) or not re.fullmatch(r"wg:[0-9]{1,19}", comment.strip()):
            continue
        tx_hash = tx.get("hash")
        try:
            before = int(tx["account_state_before"]["balance"])
            after = int(tx["account_state_after"]["balance"])
            amount = min(int(in_msg["value"]), after - before)
        except (KeyError, TypeError, ValueError):
            continue
        if amount <= 0 or not isinstance(tx_hash, str):
            continue
        result.append({"memo": comment.strip(), "tx_hash": tx_hash,
                       "amount_nanoton": str(amount), "mc_block_seqno": seqno})
    return result


def poll_once(client: httpx.Client, api_url: str, address: str,
              server_url: str, secret: str, api_key: str = "") -> int:
    response = client.get(
        f"{api_url.rstrip('/')}/transactions",
        params={"account": address, "limit": 100},
        headers={"X-API-Key": api_key} if api_key else None,
    )
    response.raise_for_status()
    credited = 0
    for transfer in incoming_transfers(response.json(), address):
        posted = client.post(
            f"{server_url.rstrip('/')}/api/internal/ton/deposits",
            json=transfer,
            headers={"X-WaysGram-Ton-Secret": secret},
        )
        if posted.status_code == 200:
            credited += 1
            print(f"зачислено {transfer['memo']}: {transfer['amount_nanoton']} наноTON", flush=True)
        elif posted.status_code != 409:
            print(f"отказ {posted.status_code}: {posted.text[:200]}", flush=True)
    return credited


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=int, default=20, help="пауза между опросами, секунды")
    parser.add_argument("--once", action="store_true", help="один проход и выход")
    options = parser.parse_args()

    address = os.getenv("WAYSGRAM_TON_ADDRESS", "").strip()
    secret = os.getenv("WAYSGRAM_TON_WATCHER_SECRET", "").strip()
    server_url = os.getenv("WAYSGRAM_SERVER_URL", "").strip()
    api_url = os.getenv("TONCENTER_URL", "https://toncenter.com/api/v3").strip().rstrip("/")
    if api_url.endswith("/v2"):
        api_url = api_url[:-2] + "v3"
    api_key = os.getenv("TONCENTER_API_KEY", "").strip()
    if not address or not secret or not server_url:
        print("нужны WAYSGRAM_TON_ADDRESS, WAYSGRAM_TON_WATCHER_SECRET и WAYSGRAM_SERVER_URL",
              file=sys.stderr)
        return 2

    try:
        address = raw_address(address)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    with httpx.Client(timeout=httpx.Timeout(20.0)) as client:
        while True:
            try:
                poll_once(client, api_url, address, server_url, secret, api_key)
            except Exception as error:  # noqa: BLE001 - вотчер не должен падать от сети
                print(f"ошибка опроса: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
            if options.once:
                return 0
            time.sleep(max(5, options.interval))


if __name__ == "__main__":
    raise SystemExit(main())
