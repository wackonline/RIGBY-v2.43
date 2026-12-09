"""Offline tests for rigby_exec.

No network and no real key. A throwaway ``Keypair`` is written to the pytest
temp directory only when a test loads or signs with the keyfile.

Not covered here, because those paths need an RPC or Jupiter payload and the
script was not changed to accept an injected client:

* ``preflight`` / ``check`` and ``limits()`` (they read balances)
* ``mint_check``, the buy path after the wallet read, ``jup_order``,
  ``jup_execute``, ``sell``, and the balance/quote body of ``monitor``
* the ``tp1`` / ``tp2`` defaulting branch, which runs only after that read
"""

import base64
import json
import math
import os
import subprocess
import sys
from datetime import timedelta, timezone
from pathlib import Path

import pytest
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.signature import Signature
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

import rigby_exec as rx


def _mint():
    token = str(Keypair().pubkey())
    assert token not in rx.BLOCKED_MINTS
    return token


def _buy(token, **fields):
    instr = {"action": "BUY", "token": token, "size_usd": 1}
    instr.update(fields)
    return instr


def _state(**overrides):
    st = {
        "day": str(rx.now().date()),
        "day_start_equity": None,
        "daily_pnl_usd": 0.0,
        "consecutive_losses": 0,
        "halt_until": None,
        "manual_halt": None,
        "open_positions": [],
        "last_close": {},
    }
    st.update(overrides)
    return st


def _write_state(mod, st):
    Path(mod.STATE_FILE).write_text(json.dumps(st))


def _log(mod):
    return Path(mod.LOG_FILE).read_text()


def _install_key(mod, path, mode):
    kp = Keypair()
    path.write_text(json.dumps(list(bytes(kp))))
    os.chmod(path, mode)
    mod.KEYFILE = str(path)
    mod._KP = None
    return kp


def _run_cli(mod, *args, stdin=None, env_overlay=None):
    env = os.environ.copy()
    for key in ("SOLANA_RPC", "JUP_API_KEY", "RIGBY_KEYFILE"):
        env.pop(key, None)
    env["RIGBY_STATE"] = mod.STATE_FILE
    env["RIGBY_LOG"] = mod.LOG_FILE
    env["RIGBY_JOURNAL"] = mod.JOURNAL
    if env_overlay:
        env.update(env_overlay)
    return subprocess.run(
        [sys.executable, str(Path(mod.__file__).resolve()), *args],
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


# ---------- pure helpers ----------

@pytest.mark.parametrize(
    "value,ok",
    [
        (0, True),
        (1, True),
        (-2, True),
        (1.5, True),
        (0.0, True),
        (True, False),
        (False, False),
        (float("nan"), False),
        (float("inf"), False),
        (float("-inf"), False),
        ("1", False),
        (None, False),
    ],
)
def test_finite_num(value, ok):
    assert rx.finite_num(value) is ok


def test_valid_pubkey_accepts_known_mints_and_generated_keys():
    for mint in (
        rx.USDC,
        rx.TOKEN_PROGRAM,
        "So11111111111111111111111111111111111111112",
        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
        "1" * 32,
    ):
        assert rx.valid_pubkey(mint) is True
    assert all(rx.valid_pubkey(str(Keypair().pubkey())) for _ in range(10))


@pytest.mark.parametrize(
    "value",
    [
        None,
        32,
        "",
        "1" * 31,
        "1" * 33,
        "1" * 44,
        "1" * 45,
        "0" * 32,
        "O" * 32,
        "I" * 32,
        "l" * 32,
        "2" + "1" * 31,
    ],
)
def test_valid_pubkey_rejects(value):
    assert rx.valid_pubkey(value) is False


def test_iso_parse_roundtrip():
    t = rx.now().replace(microsecond=123456)
    assert t.tzinfo is timezone.utc
    assert rx.parse(rx.iso(t)) == t
    fixed = rx.parse("2026-12-09T15:27:01.123456+00:00")
    assert rx.iso(fixed) == "2026-12-09T15:27:01.123456+00:00"


def test_config_figures():
    """Numbers the README quotes. Behavior tests read CONFIG themselves."""
    c = rx.CONFIG
    assert c["max_pct"] == 0.015
    assert c["max_open"] == 1
    assert c["daily_loss_pct"] == 0.08
    assert c["consec_loss_halt"] == 2
    assert c["halt_hours"] == 12
    assert c["stop_pct"] == -10.0
    assert c["trail_pct"] == 20.0
    assert c["time_stop_min"] == 20
    assert c["time_stop_min_gain_pct"] == 10.0
    assert c["cooldown_min"] == 20
    assert c["slippage_cap_pct"] == 1.5
    assert c["exit_slippage_ladder_bps"] == [300, 1000, 3000]
    assert c["max_round_trip_loss_pct"] == 5.0
    assert c["max_instr_age_s"] == 60
    assert c["default_tp1"] == 2.0
    assert c["default_tp2"] == 3.0
    assert c["min_sol_lamports"] == 10_000_000
    assert c["monitor_interval_s"] == 5
    assert rx.ALLOWED_KEYS == {
        "action", "token", "size_usd", "stop_pct", "tp1", "tp2", "time_stop_min",
    }


def test_default_paths_and_key_check_are_in_the_source():
    text = Path(rx.__file__).read_text()
    assert 'os.getenv("RIGBY_STATE", "rigby_state.json")' in text
    assert 'os.getenv("RIGBY_LOG", "rigby.log")' in text
    assert 'os.getenv("RIGBY_JOURNAL", "trades.jsonl")' in text
    assert "st_mode & 0o077" in text
    assert 'raise RuntimeError("keyfile must be chmod 600")' in text


# ---------- instruction validation (before any RPC) ----------

def test_execute_rejects_extra_keys(offline):
    instr = _buy(_mint(), slippage=1)
    assert offline.execute(instr, None) is False
    assert "unexpected keys ['slippage']" in _log(offline)
    assert not os.path.exists(offline.STATE_FILE + ".lock")


def test__execute_rejects_extra_keys(offline):
    instr = _buy(_mint(), side="sell")
    assert offline._execute(instr, None) is False
    assert "unexpected keys ['side']" in _log(offline)


@pytest.mark.parametrize("size", [float("nan"), float("inf"), float("-inf"), True, False, "1", None])
def test__execute_rejects_non_finite_size(offline, size):
    assert offline._execute(_buy(_mint(), size_usd=size), None) is False
    assert "size not a finite number" in _log(offline)
    assert "wallet state unavailable" not in _log(offline)


def test_execute_rejects_non_finite_size(offline):
    assert offline.execute(_buy(_mint(), size_usd=float("nan")), None) is False
    assert "size not a finite number" in _log(offline)


def test__execute_rejects_non_object(offline):
    assert offline._execute(["BUY"], None) is False
    assert "instruction not an object" in _log(offline)


def test__execute_rejects_non_buy(offline):
    assert offline._execute(_buy(_mint(), action="SELL"), None) is False
    assert "action must be BUY" in _log(offline)


def test__execute_rejects_bad_mint(offline):
    assert offline._execute(_buy("0" * 32), None) is False
    assert "invalid mint address" in _log(offline)


def test__execute_rejects_blocked_mint(offline):
    assert offline.valid_pubkey(offline.USDC) is True
    assert offline._execute(_buy(offline.USDC), None) is False
    assert "blocked mint" in _log(offline)


def test_stale_instruction_stops_before_network(offline):
    old = offline.now() - timedelta(seconds=offline.CONFIG["max_instr_age_s"] + 5)
    assert offline._execute(_buy(_mint()), old) is False
    text = _log(offline)
    assert "stale instruction" in text
    assert "wallet state unavailable" not in text
    assert not Path(offline.STATE_FILE).exists()


def test_structurally_valid_buy_hits_the_rpc_mock(offline, tmp_path):
    _install_key(offline, tmp_path / "hot.json", 0o600)
    assert offline.execute(_buy(_mint()), offline.now()) is False
    text = _log(offline)
    assert "wallet state unavailable" in text
    assert "offline test attempted a network call" in text
    assert "BUY " not in text
    assert not Path(offline.STATE_FILE).exists()


def test_rpc_and_jupiter_helpers_are_mocked(offline):
    with pytest.raises(AssertionError, match="network call"):
        offline.rpc("getHealth", [])
    with pytest.raises(AssertionError, match="network call"):
        offline._jup_get("/order", {})
    with pytest.raises(AssertionError, match="network call"):
        offline._jup_post("/execute", {})


# ---------- halts ----------

def test_manual_halt_persists_and_blocks(offline):
    st = _state()
    offline.manual_halt(st, "operator stop")
    assert st["manual_halt"] == "operator stop"
    assert st["halt_until"] is None
    assert offline.is_halted(st) is True
    assert "clear-halt" in _log(offline)
    loaded = offline.load_state()
    assert loaded["manual_halt"] == "operator stop"


def test_future_halt_until_blocks_without_resetting_losses(offline):
    st = _state(
        halt_until=rx.iso(rx.now() + timedelta(hours=2)),
        consecutive_losses=5,
    )
    assert offline.is_halted(st) is True
    assert st["consecutive_losses"] == 5
    assert not Path(offline.STATE_FILE).exists()


def test_past_halt_until_is_not_a_halt(offline):
    st = _state(halt_until=rx.iso(rx.now() - timedelta(seconds=5)))
    assert offline.is_halted(st) is False


def test_consecutive_loss_halt_sets_deadline_once(offline):
    st = _state(consecutive_losses=offline.CONFIG["consec_loss_halt"])
    before = offline.now()
    assert offline.is_halted(st) is True
    assert st["consecutive_losses"] == 0
    until = offline.parse(st["halt_until"])
    hours = offline.CONFIG["halt_hours"]
    assert abs((until - before).total_seconds() - hours * 3600) < 2
    assert "HALT TRIGGERED" in _log(offline)
    assert offline.is_halted(st) is True
    assert st["halt_until"] == rx.iso(until)


def test_losses_below_threshold_do_not_halt(offline):
    n = offline.CONFIG["consec_loss_halt"] - 1
    st = _state(consecutive_losses=n)
    assert offline.is_halted(st) is False
    assert st["consecutive_losses"] == n
    assert st["halt_until"] is None


def test_daily_loss_at_threshold_halts(offline):
    dse = 100.0
    threshold = -dse * offline.CONFIG["daily_loss_pct"]
    st = _state(day_start_equity=dse, daily_pnl_usd=threshold, consecutive_losses=1)
    assert offline.is_halted(st) is True
    assert st["consecutive_losses"] == 0
    assert st["halt_until"] is not None
    saved = json.loads(Path(offline.STATE_FILE).read_text())
    assert saved["halt_until"] == st["halt_until"]


def test_daily_loss_above_threshold_does_not_halt(offline):
    dse = 100.0
    threshold = -dse * offline.CONFIG["daily_loss_pct"]
    st = _state(
        day_start_equity=dse,
        daily_pnl_usd=math.nextafter(threshold, math.inf),
        consecutive_losses=0,
    )
    assert offline.is_halted(st) is False
    assert st["halt_until"] is None


def test_daily_pnl_without_day_start_does_not_halt(offline):
    st = _state(day_start_equity=None, daily_pnl_usd=-1e9, consecutive_losses=0)
    assert offline.is_halted(st) is False


def test_clear_halt_cli_clears_manual_halt_only(offline):
    future = rx.iso(rx.now() + timedelta(hours=3))
    _write_state(offline, _state(
        day_start_equity=40.0,
        daily_pnl_usd=-1.0,
        consecutive_losses=1,
        halt_until=future,
        manual_halt="operator stop",
        last_close={"mint": "2026-12-09T00:00:00+00:00"},
    ))
    proc = _run_cli(offline, "clear-halt")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "manual halt cleared by owner" in proc.stdout
    loaded = offline.load_state()
    assert loaded["manual_halt"] is None
    assert loaded["halt_until"] == future
    assert loaded["daily_pnl_usd"] == -1.0
    assert loaded["consecutive_losses"] == 1
    assert loaded["day_start_equity"] == 40.0
    assert loaded["last_close"] == {"mint": "2026-12-09T00:00:00+00:00"}
    # Timed halt is still in force. clear-halt does not lift it.
    assert offline.is_halted(loaded) is True
    assert loaded["halt_until"] == future
    assert not os.path.exists(offline.STATE_FILE + ".lock")


def test_clear_halt_cli_then_not_halted(offline):
    _write_state(offline, _state(manual_halt="operator stop", day_start_equity=10.0))
    proc = _run_cli(offline, "clear-halt")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    loaded = offline.load_state()
    assert loaded["manual_halt"] is None
    assert loaded["day_start_equity"] == 10.0
    assert offline.is_halted(loaded) is False


def test_clear_halt_cli_creates_state_when_missing(offline):
    assert not Path(offline.STATE_FILE).exists()
    proc = _run_cli(offline, "clear-halt")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    loaded = offline.load_state()
    assert loaded["manual_halt"] is None
    assert loaded["open_positions"] == []
    assert loaded["day"] == str(rx.now().date())


# ---------- state ----------

def test_state_round_trip(offline):
    token = _mint()
    opened = rx.iso(rx.now())
    st = _state(
        day_start_equity=12.5,
        daily_pnl_usd=-0.25,
        consecutive_losses=1,
        open_positions=[{
            "token": token,
            "decimals": 6,
            "token_raw": 10,
            "cost_usd": 1.25,
            "peak_value_usd": 1.5,
            "opened_at": opened,
            "tp1": 2.0,
            "tp2": 3.0,
            "tp1_hit": False,
            "realized_usd": 0.0,
        }],
        last_close={token: opened},
    )
    offline.save_state(st)
    assert offline.load_state() == st


def test_missing_state_is_the_default(offline):
    loaded = offline.load_state()
    assert loaded == _state()


def test_corrupt_state_refuses_to_run(offline):
    Path(offline.STATE_FILE).write_text("{")
    with pytest.raises(RuntimeError, match="state unreadable, refusing to run"):
        offline.load_state()
    assert Path(offline.STATE_FILE).read_text() == "{"


def test_day_rollover_resets_in_memory_only(offline):
    yesterday = str((rx.now() - timedelta(days=1)).date())
    offline.save_state(_state(
        day=yesterday,
        day_start_equity=80.0,
        daily_pnl_usd=-3.0,
        consecutive_losses=1,
        manual_halt="keep",
    ))
    loaded = offline.load_state()
    assert loaded["day"] == str(rx.now().date())
    assert loaded["daily_pnl_usd"] == 0.0
    assert loaded["day_start_equity"] is None
    assert loaded["consecutive_losses"] == 1
    assert loaded["manual_halt"] == "keep"
    on_disk = json.loads(Path(offline.STATE_FILE).read_text())
    assert on_disk["day"] == yesterday
    assert on_disk["daily_pnl_usd"] == -3.0
    assert on_disk["day_start_equity"] == 80.0


# ---------- keyfile and local signing ----------

@pytest.mark.parametrize("mode", [0o644, 0o640, 0o666])
def test_keyfile_loose_permissions_refused(offline, tmp_path, mode):
    _install_key(offline, tmp_path / "hot.json", mode)
    with pytest.raises(RuntimeError, match="keyfile must be chmod 600"):
        offline.keypair()
    assert offline._KP is None


def test_keyfile_chmod_600_loads_throwaway_key(offline, tmp_path):
    path = tmp_path / "hot.json"
    kp = _install_key(offline, path, 0o600)
    raw = json.loads(path.read_text())
    assert isinstance(raw, list) and len(raw) == 64
    assert os.stat(path).st_mode & 0o077 == 0
    loaded = offline.keypair()
    assert str(loaded.pubkey()) == str(kp.pubkey())
    assert offline.keypair() is loaded


def _self_transfer(payer):
    ix = transfer(TransferParams(
        from_pubkey=payer.pubkey(), to_pubkey=payer.pubkey(), lamports=1,
    ))
    return MessageV0.try_compile(payer.pubkey(), [ix], [], Hash.default())


def test_sign_b64_signs_throwaway_key(offline, tmp_path):
    kp = _install_key(offline, tmp_path / "hot.json", 0o600)
    msg = _self_transfer(kp)
    unsigned = VersionedTransaction.populate(msg, [Signature.default()])
    blob = base64.b64encode(bytes(unsigned)).decode()
    out = VersionedTransaction.from_bytes(base64.b64decode(offline.sign_b64(blob)))
    assert out.signatures[0].verify(kp.pubkey(), to_bytes_versioned(out.message))


def test_sign_b64_rejects_when_wallet_is_not_a_required_signer(offline, tmp_path):
    _install_key(offline, tmp_path / "hot.json", 0o600)
    other = Keypair()
    tx = VersionedTransaction(_self_transfer(other), [other])
    blob = base64.b64encode(bytes(tx)).decode()
    with pytest.raises(RuntimeError, match="wallet is not a required signer"):
        offline.sign_b64(blob)


# ---------- env ----------

@pytest.mark.parametrize("missing", ["RPC_URL", "JUP_KEY", "KEYFILE"])
def test_require_env_raises_when_one_var_is_missing(offline, missing):
    setattr(offline, missing, "")
    with pytest.raises(RuntimeError, match="set SOLANA_RPC, JUP_API_KEY, RIGBY_KEYFILE"):
        offline._require_env()


def test_require_env_raises_when_all_missing(offline):
    offline.RPC_URL = ""
    offline.JUP_KEY = ""
    offline.KEYFILE = ""
    with pytest.raises(RuntimeError, match="set SOLANA_RPC, JUP_API_KEY, RIGBY_KEYFILE"):
        offline._require_env()


def test_require_env_passes_when_all_set(offline):
    offline._require_env()


# ---------- journal / report ----------

def test_report_empty_and_blank_lines(offline, capsys):
    offline.report()
    assert capsys.readouterr().out == "No closed trades yet.\n"
    Path(offline.JOURNAL).write_text("\n  \n")
    offline.report()
    assert capsys.readouterr().out == "No closed trades yet.\n"


def test_report_ignores_unclosed_partials(offline, capsys):
    offline.journal("EXIT", token="a", pnl_usd=1.0, closed=False)
    offline.report()
    assert capsys.readouterr().out == "No closed trades yet.\n"


def test_report_folds_partials_into_the_closed_trade(offline, capsys):
    offline.journal("BUY", token="a", cost_usd=1, tokens_raw=2, equity_usd=9, pnl_usd=999)
    offline.journal("EXIT", token="a", pnl_usd=2.0, closed=True)
    offline.journal("EXIT", token="b", pnl_usd=-1.0, closed=False)
    offline.journal("EXIT", token="b", pnl_usd=-0.5, closed=True)
    offline.report()
    out = capsys.readouterr().out
    assert "Closed trades: 2 | win rate: 50%" in out
    assert "Total net: $0.5000 | expectancy/trade: $0.2500" in out
    assert "Avg win: $2.0000 | avg loss: $-1.5000" in out
    assert "Profit factor: 1.33 | best: $2.0000 | worst: $-1.5000" in out
    row = json.loads(Path(offline.JOURNAL).read_text().splitlines()[0])
    assert row["event"] == "BUY"
    rx.parse(row["ts"])


def test_report_profit_factor_inf_when_no_losses(offline, capsys):
    offline.journal("EXIT", token="a", pnl_usd=4.0, closed=True)
    offline.report()
    out = capsys.readouterr().out
    assert "Closed trades: 1 | win rate: 100%" in out
    assert "Profit factor: inf" in out
    assert "avg loss: $0.0000" in out


# ---------- CLI wiring that stays offline ----------

@pytest.mark.parametrize("args", [["status"], ["not-a-command"], []])
def test_status_cli_and_unknown_command(offline, args):
    proc = _run_cli(offline, *args)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "open=0" in proc.stdout
    assert "daily_pnl=0.0000" in proc.stdout
    assert "manual_halt=None" in proc.stdout
    assert "halted=False" in proc.stdout
    assert not Path(offline.STATE_FILE).exists()


def test_report_cli_empty(offline):
    proc = _run_cli(offline, "report")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "No closed trades yet." in proc.stdout


def test_submit_cli_skips_none(offline):
    proc = _run_cli(offline, "submit", stdin="INSTRUCTION: none\n")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "SKIP: no instruction" in proc.stdout


def test_submit_cli_rejects_unparseable(offline):
    proc = _run_cli(offline, "submit", stdin="this is not json")
    assert proc.returncode == 1
    assert "unparseable instruction" in proc.stdout


def test_submit_cli_rejects_extra_keys_without_network(offline):
    proc = _run_cli(
        offline,
        "submit",
        stdin=json.dumps({"action": "BUY", "token": "x", "size_usd": 1, "nope": True}),
        env_overlay={
            "SOLANA_RPC": "http://rpc.invalid/offline",
            "JUP_API_KEY": "offline",
            "RIGBY_KEYFILE": offline.KEYFILE,
        },
    )
    assert proc.returncode == 1, proc.stderr + proc.stdout
    assert "unexpected keys ['nope']" in proc.stdout
    assert "network call" not in proc.stdout
    assert "network call" not in proc.stderr
