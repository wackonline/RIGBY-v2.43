# RIGBY v2.43

RIGBY v2.43 is an experimental Solana trading agent, and it is a work in progress. The name is a play on "rug pull". The script header calls this build alpha.

`rigby_exec.py` is the execution layer. A caller proposes one buy. This process checks the instruction, signs the Jupiter transaction, and posts it to Jupiter Swap API V2 (`GET /order`, `POST /execute`). The base asset is USDC. The wallet needs USDC to trade and a little SOL for fees and rent.

From another program, with the repo root on `PYTHONPATH`:

```python
from rigby_exec import execute, monitor
```

Run `execute` and `monitor` on the same host. They share one state file, and a lock file serializes access to it.

## Safety

**This program trades real funds with a real Solana keypair.**

Use a fresh wallet, and keep only as much USDC and SOL in it as you are willing to lose. Never commit keypair files or `.env`. `.gitignore` ignores `.env` and common keypair names (`*keypair*.json`, `*keyfile*.json`, `*wallet*.json`, `id.json`, `keys/`, `keyfiles/`). A keypair saved under any other name is still a secret: add that name to `.gitignore` and check `git status` before you commit. The key itself is the JSON file. The env var holds the path only.

Before `python rigby_exec.py loop`, run `check`, then `limits`, then `status`, and read the output.

* `check` calls your RPC and Jupiter and exits 1 when a check fails.
* `limits` reads the USDC balance and prints the size cap. It needs the keyfile and the RPC.
* `status` reads local state and calls `is_halted`. When the daily-loss rule or the consecutive-loss rule is already met, that call records a timed halt and saves the state file. `status` is also what runs when the command is missing or unrecognized.

`clear-halt` is the owner command from the script header. The command checks only that this process can write the state file. It sets `manual_halt` to `None` and saves. `halt_until`, `daily_pnl_usd`, and `consecutive_losses` stay as they were. A timed halt still blocks new buys until `halt_until`. Clearing a halt leaves open positions in the state file. `loop` keeps calling `monitor` during a halt; `monitor` does not consult `is_halted`. New buys go through `execute`, which rejects the instruction when `is_halted` is true.

There is no warranty. This is not financial advice.

## Requirements

Verified on CPython 3.12.3:

* `requests==2.34.2`
* `solders==0.29.0` (`Keypair`, `VersionedTransaction`, `to_bytes_versioned`)

Pins are in `requirements.txt`. Tests use `pytest`, which is not part of that file.

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Run the CLI from the repository root. With the venv active, `python` is the interpreter that has the dependencies.

## Environment

The script reads these once, at import. Set them in the environment of the process. Relative paths use the working directory.

| Variable | Required for trading | Role |
| --- | --- | --- |
| `SOLANA_RPC` | yes | RPC URL |
| `JUP_API_KEY` | yes | Jupiter key, sent as the `x-api-key` header. The script header points at `developers.jup.ag/portal`. |
| `RIGBY_KEYFILE` | yes | Path to a Solana CLI keypair file: a JSON array of 64 integers |
| `RIGBY_STATE` | no | State file. Default `rigby_state.json` |
| `RIGBY_JOURNAL` | no | Append-only fill journal. Default `trades.jsonl` |
| `RIGBY_LOG` | no | Log file. Default `rigby.log`. The same lines are printed to stdout |

In `keypair()`, if `os.stat(KEYFILE).st_mode & 0o077` is non-zero, the script raises `RuntimeError: keyfile must be chmod 600` and does not load the key. Any group or other permission bit fails that check.

```bash
chmod 600 "$RIGBY_KEYFILE"
```

The log lines the script formats do not include the keypair bytes. An exception raised while opening the keyfile can include the path, and callers that log that exception (for example `wallet state unavailable`) will write that text to the log.

`_require_env()` raises `RuntimeError: set SOLANA_RPC, JUP_API_KEY, RIGBY_KEYFILE` when any of those three is empty. `check`, `submit`, `execute`, and `monitor` / `loop` call it. `limits` goes straight to the keyfile and the USDC balance. `report`, `status`, and `clear-halt` do not call it.

## Commands

With no command, or with a command the script does not recognize, it runs `status`.

* `python rigby_exec.py check` — preflight: env, key, RPC, Jupiter key, balances
* `python rigby_exec.py limits` — prints `EQUITY_USD` / `MAX_SIZE_USD` for the LLM cycle input
* `python rigby_exec.py submit` — reads LLM output (or bare JSON) on stdin, runs `execute()`
* `python rigby_exec.py loop` — runs `monitor()` on a timer (keep running)
* `python rigby_exec.py report` — expectancy stats from the trade journal (real fills)
* `python rigby_exec.py status` — logs the open-position count, daily PnL, `manual_halt`, and whether a halt is in effect
* `python rigby_exec.py clear-halt` — owner-only: clears a manual halt

`submit` parses stdin with `parse_instruction`. If a line, after stripping, starts with `INSTRUCTION:`, the body is the text after the first colon with spaces and backticks removed. A body that starts with `none` in any case makes `submit` log `SKIP: no instruction` and exit 0. Otherwise that body is JSON. With no such line, the whole stdin is JSON. Unparseable input logs `REJECT: unparseable instruction` and exits 1. A parsed object is passed to `execute(instr, generated_at=now())`. `now()` is taken after stdin is parsed, so a normal `submit` is inside `max_instr_age_s` unless the clock moves. Exit 0 means `execute` returned true. Exit 1 means it returned false.

`loop` logs `RIGBY monitor loop started`, calls `monitor()`, and on `Exception` logs `monitor error` and continues. It then sleeps `CONFIG["monitor_interval_s"]` (5 seconds). `KeyboardInterrupt` is not caught, so Ctrl-C stops the process.

`check` logs wallet, SOL balance, USDC balance, and a Jupiter quote of 1 USDC (`10 ** 6` raw units) into wrapped SOL at 50 bps. When those four succeed, it still fails if SOL is below `min_sol_lamports` (10,000,000 lamports, 0.01 SOL) or if the USDC balance is 0. Exit 0 logs `READY` and the `limits()` dict. Exit 1 means a step failed.

`limits()` returns `EQUITY_USD` and `MAX_SIZE_USD`, each rounded to 4 decimal places. The CLI prints that dict as JSON. Equity is the USDC balance plus the `cost_usd` of open positions, not a mark-to-market value. `MAX_SIZE_USD` is equity times `max_pct`.

`report` reads only the journal. Its docstring states that PnL is USDC out minus USDC in at the recorded fills, and that the figure excludes SOL network fees, priority fees, and token-account rent.

## CONFIG

These constants live in `CONFIG` in `rigby_exec.py`. The buy and exit paths below are what the script does with them.

The file header says an instruction can only tighten these limits. The code reads `action`, `token`, `size_usd`, `tp1`, and `tp2` from the instruction. `size_usd` must sit inside `(0, equity * max_pct]`. `tp1` and `tp2` are used when both are finite numbers and `1 < tp1 < tp2`; otherwise the defaults below are used. `stop_pct` and `time_stop_min` are allowed keys on an instruction. Exit math uses the CONFIG values, not those fields.

| Key | Value | What the code does with it |
| --- | --- | --- |
| `max_pct` | 0.015 | Buy size cap, as a fraction of equity |
| `max_open` | 1 | Maximum open positions |
| `daily_loss_pct` | 0.08 | Timed halt when realized daily PnL is at or below minus this fraction of `day_start_equity` |
| `consec_loss_halt` | 2 | Timed halt when consecutive losing full closes reach this count |
| `halt_hours` | 12 | Length of a timed halt |
| `stop_pct` | -10 | Full exit when percent versus cost is at or below this |
| `trail_pct` | 20 | Full exit when drawdown from the peak is at least this percent and the peak is above cost |
| `time_stop_min` | 20 | Age, in minutes, for the time stop and for a no-quote exit |
| `time_stop_min_gain_pct` | 10 | Time stop fires when percent versus cost is below this |
| `cooldown_min` | 20 | Minutes after a full close before another buy of that mint |
| `slippage_cap_pct` | 1.5 | `slippageBps` sent on entry and on the sell quote is this times 100. A buy is rejected when `abs(priceImpact)` is greater than this number |
| `exit_slippage_ladder_bps` | 300, 1000, 3000 | Sell attempts, in that order |
| `max_round_trip_loss_pct` | 5 | Maximum loss allowed on the pre-buy sell quote |
| `max_instr_age_s` | 60 | Reject `generated_at` older than this many seconds |
| `default_tp1` | 2 | Default multiple of cost for a half sell |
| `default_tp2` | 3 | Default multiple of cost for a full sell |
| `min_sol_lamports` | 10000000 | Minimum SOL (0.01) before a buy, and in `check` |
| `monitor_interval_s` | 5 | Sleep between `monitor` passes in `loop` |

Allowed instruction keys are `action`, `token`, `size_usd`, `stop_pct`, `tp1`, `tp2`, and `time_stop_min`. Any other key is rejected.

## State

`load_state` reads `RIGBY_STATE`. A missing file starts as:

* `day`: today's UTC date
* `day_start_equity`: `None`
* `daily_pnl_usd`: `0.0`
* `consecutive_losses`: `0`
* `halt_until`: `None`
* `manual_halt`: `None`
* `open_positions`: `[]`
* `last_close`: `{}`

Invalid JSON, or a read error, raises `RuntimeError` (`state unreadable, refusing to run`) and leaves the file in place.

When `day` is not today's UTC date, `load_state` sets `day` to today, `daily_pnl_usd` to `0.0`, and `day_start_equity` to `None` on the object it returns. Other fields stay. That rollover is written only when something else saves.

`save_state` writes a temporary file in the state file's directory and replaces the state file with `os.replace`.

The lock path is the state path plus `.lock` (default `rigby_state.json.lock`). `execute`, `monitor`, and `clear-halt` create it with an exclusive create. A lock file whose mtime is older than 300 seconds is removed as stale. Waiting longer than 30 seconds raises `RuntimeError: state lock timeout`. The lock is removed when the section finishes. `status`, `limits`, and `report` do not take the lock. `status` can still save, because a halt armed inside `is_halted` calls `save_state`.

An open position recorded by a buy has `token`, `decimals`, `token_raw`, `cost_usd`, `peak_value_usd`, `opened_at`, `tp1`, `tp2`, `tp1_hit`, and `realized_usd`.

`last_close` maps a mint to the UTC timestamp of the last full close of that mint.

When the wallet read succeeds, SOL is at least `min_sol_lamports`, and `day_start_equity` is empty, the script stores that equity and saves, then applies the size cap. Later daily-loss math uses that stored figure. Realized PnL is what moves `daily_pnl_usd` (sells, and a position whose chain balance is already zero). Unrealized price movement does not.

## Journal

`journal()` appends one JSON object per line to `RIGBY_JOURNAL`: `ts` (UTC ISO timestamp), `event`, and the fields of that fill. Trade writes happen while the state lock is held. `journal()` itself does not take a separate lock. `report()` reads the file without the state lock. A journal line that is not JSON raises `JSONDecodeError` from `report()`.

* `BUY`: `token`, `cost_usd`, `tokens_raw`, `equity_usd`. On a Jupiter execute response, `cost_usd` is `totalInputAmount` in USDC. When that response fails, the chain balance shows tokens, and the script records the position anyway, `cost_usd` is the requested size.
* `EXIT` from a sell: `token`, `reason`, `proceeds_usd`, `cost_sold_usd`, `pnl_usd`, `slippage_bps`, `closed`.
* `EXIT` when monitor sees a chain balance of zero (`reason` `RECONCILE_ZERO`): `token`, `proceeds_usd` 0, `cost_sold_usd`, `pnl_usd` equal to minus the recorded cost, `closed` true. That row has no `slippage_bps`.

`report()` uses `EXIT` rows only. It adds `pnl_usd` into a per-token total. When `closed` is true, that total is one closed trade and the token total is dropped. A partial stays in the total until a closed row for that token. With no closed trade it prints `No closed trades yet.` Otherwise it prints the count, win rate, total net, expectancy per trade, average win, average loss, profit factor, best, and worst. With no losing closed trade the profit factor is `inf`.

## Halts

`is_halted` returns true in any of these cases:

1. `manual_halt` is set. The other fields are left as they are.
2. `halt_until` parses as a timestamp still in the future. The loss counters are left as they are.
3. `day_start_equity` is set and `daily_pnl_usd` is less than or equal to `-day_start_equity * daily_loss_pct` (0.08).
4. `consecutive_losses` is greater than or equal to `consec_loss_halt` (2). This does not require `day_start_equity`.

Cases 3 and 4 also set `halt_until` to now plus `halt_hours` (12), set `consecutive_losses` to 0, log `HALT TRIGGERED`, save, and return true. A later call, while `halt_until` is still in the future, returns true and does not extend the deadline.

`manual_halt(reason)` sets `manual_halt` to that string, saves, and logs `MANUAL HALT` plus `python rigby_exec.py clear-halt`.

The script calls `manual_halt` when:

* a buy's execute response failed and the follow-up token-balance read also failed
* every slippage rung failed to sell
* monitor sees a chain balance below 99% of the recorded `token_raw` (the log reason starts with `reconcile mismatch`)

A reconcile halt does not abort the rest of that `monitor` pass. A zero chain balance is booked as a full loss (`RECONCILE_ZERO`), `consecutive_losses` is incremented, `last_close` is set, and the position is dropped. A non-zero shortfall scales `cost_usd` and `token_raw` down to the chain balance, and the pass may still quote and sell.

While `is_halted` is true, `_execute` logs `REJECT: halted` and returns false. If that same call is what armed a timed halt, the new `halt_until` is saved before the reject.

`clear-halt` takes the state lock, loads state, sets `manual_halt` to `None`, saves, and logs `manual halt cleared by owner`.

A full close inside `sell` (the position's `token_raw` is then 0) sets `consecutive_losses` to 0 when `realized_usd` is greater than or equal to 0, and increments it when `realized_usd` is negative. It also sets `last_close` for that mint. Partials update `daily_pnl_usd` and `realized_usd` and leave the consecutive-loss counter unchanged until the position is flat. `realized_usd` is the sum of fill PnL on that position, so a winning partial followed by a larger losing remainder counts as one losing close.

## Buys

`execute` holds the state lock and calls `_execute`. After the env check, the state load, and the halt check, `_execute` rejects the instruction when:

* it is not a dict
* it contains a key outside the allowed set
* `action` is not `BUY`
* `token` is not a base58 string that decodes to exactly 32 bytes (`valid_pubkey`; length must be 32 to 44)
* `token` is wrapped SOL, USDC (`EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v`), or USDT (`Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB`)
* `size_usd` is not a finite number (`bool` is rejected; `True` is not treated as 1)
* `generated_at` is set and is older than `max_instr_age_s`

The next checks call the RPC and Jupiter. In order, the buy is rejected when SOL is below `min_sol_lamports`, the size is outside `(0, equity * max_pct]`, an open position already exists (`max_open` is 1), the mint is already held, the mint is still inside `cooldown_min` of `last_close`, or `mint_check` fails. `mint_check` requires the mint account to be owned by the classic SPL token program (`TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA`), to be a mint, and to have both `mintAuthority` and `freezeAuthority` unset. The file comment notes that this owner check rejects Token-2022.

The Jupiter order must include a transaction, `abs(priceImpact)` must be within `slippage_cap_pct`, and `outAmount` must be positive. The script then quotes selling that output back to USDC. The buy is rejected when that quote fails, the quoted USDC is 0, `abs(priceImpact)` is above the cap, or the quoted USDC is below `cost * (1 - max_round_trip_loss_pct / 100)`.

`tp1` and `tp2` are resolved after that quote. The script signs only the wallet's required-signer slot on the versioned transaction and posts `{signedTransaction, requestId}` to `/execute`, including `lastValidBlockHeight` when the order has one. Jupiter `status` must be `Success`. The position is appended and a `BUY` journal row is written.

When the execute response fails and the chain balance of the mint is positive, the position is recorded from that balance, `cost_usd` is the requested size, and the log says the buy landed despite the error. When that balance is 0, the buy is rejected as not landed. When the balance cannot be read, `manual_halt` is set and `execute` returns false.

## Exits

`monitor` walks `open_positions`. For each position it reads the chain balance. The reconcile behavior is in the halt section above. It then quotes an exit to USDC.

When the exit quote throws or the quoted USDC value is 0, a position at least `time_stop_min` minutes old is sold in full with reason `NO_QUOTE_TIMEOUT`. A younger position is left in place for this pass.

With a quote, `peak_value_usd` becomes the max of the stored peak and the quoted value. Percent versus cost is `(value / cost - 1) * 100`. The first matching reason sells 100%:

* `HARD_STOP`: percent versus cost is at or below `stop_pct`
* `TRAIL`: peak is above cost, and drawdown from the peak is at least `trail_pct` percent
* `TP2`: `value / cost` is at least the position's `tp2` (a multiple of cost, not a percent)
* `TIME_STOP`: age is at least `time_stop_min` and percent versus cost is below `time_stop_min_gain_pct`

When none of those match, and `value / cost` is at least `tp1`, and `tp1_hit` is false, it sells half the recorded raw balance (`int(token_raw * 0.5)`) with reason `TP1_PARTIAL`. On a successful partial, `tp1_hit` becomes true and `peak_value_usd` is halved.

`sell` tries `exit_slippage_ladder_bps` in order. The first fill updates the position, adds the fill PnL to `daily_pnl_usd`, writes an `EXIT` journal row, and returns true. When every rung fails, it sets a manual halt (`CRITICAL: could not sell ...`) and returns false. Positions with `token_raw` of 0 are removed, and `monitor` saves state at the end of the pass.

## Tests

```bash
pip install pytest
python -m pytest
```

The tests are offline. They mock `requests.get`, `requests.post`, and `requests.request`, and they replace `socket.socket` so a stray connection fails the test. State, the journal, and the log go to a temporary directory. Signing tests generate a throwaway `Keypair` in that directory.

They cover `finite_num`, `valid_pubkey`, `iso` / `parse`, the early rejects in `execute` / `_execute` (extra keys, non-finite size, and the other rejects that return before RPC), `manual_halt` / `is_halted` / `clear-halt`, state load/save, the keyfile mode check, `_require_env`, local `sign_b64` on the throwaway key, and `report()` on a journal built in the temp directory.

Left out, because each one needs an RPC or Jupiter payload and the script was not changed to take an injected client: `check`, `limits()`, `mint_check`, the buy path after the wallet read, `jup_order`, `jup_execute`, `sell`, and the balance and quote body of `monitor`. The `tp1` / `tp2` defaulting branch sits after the equity read, so the tests do not reach it.

## License

MIT. See [LICENSE](LICENSE). Copyright (c) 2026 wackonline.
