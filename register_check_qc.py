#!/usr/bin/env python3
"""List EVERY chip that fails the base-register check, over several rounds.

base.main() checks registers 82/83/125/129 chip by chip and gives up at the
first chip that fails, so its errors only ever name one chip. This script does
the same setup as base.main() (power, hard reset, network init, write the base
registers) but then checks every chip separately and keeps going, so it can
tell "a few chips are dead" apart from "the whole tile is unreliable".

Each round:
  1. base.main(enforce=False)  -- same hardware steps the GUI runs
  2. enforce_registers() on each chip separately (same timeout/n as base.py)
  3. after --hold_s seconds, verify_registers() again on the chips that passed,
     to catch chips that take the write but lose it again

Every packet that comes back is also checked for its DIRECTION. A genuine
config reply travels toward the PACMAN (downstream_marker = 1). Our own read
requests travel away from it (downstream_marker = 0) and carry data = 0, so a
"reply" marked 0 that reaches the PACMAN is an echo of a request, not a real
register value. larpix ignores the direction and keeps the last packet it sees,
so echoes show up as registers reading 0. For each failing chip the output
shows both, e.g.  r129=0 | r129 real{15:2} echo{0:10}

Nothing else (GUI jobs included) may use the PACMAN while this runs.

    python3 register_check_qc.py --controller_config <hydra.json> --rounds 5
"""

import argparse
import time
from collections import Counter, defaultdict

import base

BASE_REGISTERS = [82, 83, 125, 129]   # vref_dac, vcm_dac, miso diff, adc_hold_delay
PACKET_NAMES = {0: "data", 1: "test", 2: "config_write", 3: "config_read"}


def describe_reads(diff_for_chip):
    """{reg: (expected, read)} -> 'r129=0' / 'r129=None' (None = no reply)."""
    return ",".join("r%d=%s" % (reg, vals[1])
                    for reg, vals in sorted(diff_for_chip.items()))


def describe_directions(readbacks, chip, registers):
    """'r129 real{15:2} echo{0:10}' for each register, from one check's packets.

    real = travelling toward the PACMAN (a genuine reply),
    echo = travelling away from it (one of our own requests coming back).
    """
    parts = []
    for reg in sorted(registers):
        seen = readbacks.get((chip, reg), Counter())
        real = {v: k for (d, v), k in seen.items() if d == "real"}
        echo = {v: k for (d, v), k in seen.items() if d == "echo"}
        parts.append("r%d real%s echo%s" % (reg, real or "{}", echo or "{}"))
    return " ".join(parts)


MASKED = "[masked] "


def masked_tag(readbacks, chip, diff_for_chip):
    """MASKED if every failing register DID get a real reply with the right value.

    That chip is configured correctly; only an echo arriving after the real
    reply made larpix report a mismatch. It must not be called dead.
    """
    if not diff_for_chip:
        return ""
    for reg, (expected, _read) in diff_for_chip.items():
        seen = readbacks.get((chip, reg), Counter())
        if seen[("real", expected)] == 0:
            return ""
    return MASKED


class PacketTally:
    """Everything learned from the packets that came back, all checks in a round.

    larpix keeps EVERY packet it receives in c.reads and never drops them. On a
    tile that is streaming packets during configuration that list grows without
    limit (the first version of this script reached 60+ GB), so drain() empties
    it after every check, after tallying what was in it.
    """

    N_FIRST = 10                           # wrong-way packets kept verbatim

    def __init__(self, t0=None):
        self.t0 = time.time() if t0 is None else t0
        self.data = defaultdict(int)       # chip -> data packets
        self.wrong_way = Counter()         # packet type -> count travelling away
        self.wrong_by_uart = Counter()     # UART the PACMAN received it on -> count
        self.wrong_detail = Counter()      # (uart, chip_id, type, register) -> count
        self.first_wrong = []              # the first N_FIRST, in arrival order
        self.real_replies = 0
        self.echoes = 0
        self.packets = 0                   # everything received, any kind

    def wrong_total(self):
        return sum(self.wrong_by_uart.values())

    def _note_wrong_way(self, packet, ptype):
        name = PACKET_NAMES.get(ptype, ptype)
        self.wrong_way[name] += 1
        key = getattr(packet, "chip_key", None)
        uart = int(key.io_channel) if key is not None else None
        chip = int(packet.chip_id)
        reg = (packet.register_address
               if ptype in (packet.CONFIG_READ_PACKET, packet.CONFIG_WRITE_PACKET)
               else None)
        self.wrong_by_uart[uart] += 1
        self.wrong_detail[(uart, chip, name, reg)] += 1
        if len(self.first_wrong) < self.N_FIRST:
            data = (packet.register_data if reg is not None else None)
            self.first_wrong.append((time.time() - self.t0, uart, chip, name, reg, data))

    def drain(self, c):
        """Tally c.reads, empty it, return this check's config readbacks.

        Returns {(chip, register): Counter({("real"|"echo", value): count})}.
        """
        readbacks = defaultdict(Counter)
        for collection in c.reads:
            self.packets += len(collection)
            for packet in collection:
                # PACMAN timestamp/sync/trigger packets have no direction bit
                marker = getattr(packet, "downstream_marker", None)
                if marker is None:
                    continue
                ptype = packet.packet_type
                if marker == 0:
                    self._note_wrong_way(packet, ptype)
                if ptype == packet.DATA_PACKET:
                    self.data[base.chip_key_to_string(packet.chip_key)] += 1
                elif ptype == packet.CONFIG_READ_PACKET:
                    direction = "real" if marker == 1 else "echo"
                    if marker == 1:
                        self.real_replies += 1
                    else:
                        self.echoes += 1
                    key = (base.chip_key_to_string(packet.chip_key),
                           packet.register_address)
                    readbacks[key][(direction, packet.register_data)] += 1
        c.reads.clear()
        return readbacks


def chip_selected(chip_key, only_chips):
    return not only_chips or int(chip_key.chip_id) in only_chips


def progress(i, total, key, t0, tally, result):
    print("  [%d/%d] %-8s %5.1fs  %8d packets, %8d wrong-way so far  %s"
          % (i, total, key, time.time() - t0, tally.packets, tally.wrong_total(),
             result), flush=True)


FLOOD_PER_S = 100     # wrong-way packets per second that count as a flood
FLOOD_TAG = "[flood] "  # failure happened after a flood had already started


def listen(c, tally, seconds, t0):
    """Send NOTHING for `seconds`; print what arrives each second.

    Tells apart a flood that starts on its own (noise / damaged link) from one
    that only starts when we send packets. Returns the onset time or None.
    """
    print("  listening for %ds without sending anything ..." % seconds, flush=True)
    onset = None
    for s in range(1, seconds + 1):
        before_p, before_w = tally.packets, tally.wrong_total()
        before_uart = Counter(tally.wrong_by_uart)
        c.run(1.0, "listen")
        tally.drain(c)
        dp, dw = tally.packets - before_p, tally.wrong_total() - before_w
        by_uart = {u: tally.wrong_by_uart[u] - before_uart[u]
                   for u in tally.wrong_by_uart if tally.wrong_by_uart[u] != before_uart[u]}
        print("  listen %3ds (%5.1fs since setup): %7d packets, %7d wrong-way  %s"
              % (s, time.time() - t0, dp, dw, by_uart or ""), flush=True)
        if onset is None and dw >= FLOOD_PER_S:
            onset = time.time() - t0
            print("  *** FLOOD STARTED on its own, %.1fs after setup, with nothing"
                  " being sent ***" % onset, flush=True)
    if onset is None:
        print("  no flood while listening: it did not start on its own in %ds" % seconds,
              flush=True)
    return onset


def run_round(controller_config, timeout, n, n_verify, hold_s, only_chips=None,
              listen_s=0, listen_only=False):
    """One full setup + check of all chips.

    Returns ({chip: failure_label}, n_chips, PacketTally).
    Chips are checked ONE AT A TIME, exactly like base.py, but without
    stopping at the first failure. Checking all chips in one call does not
    work: larpix starts the reply timeout before sending, so 400 read requests
    use up the whole window being sent and almost every chip looks silent.
    """
    t0 = time.time()
    c = base.main(controller_config=controller_config, enforce=False, verbose=False)
    failures = {}
    passed = []
    tally = PacketTally(t0)
    try:
        tally.drain(c)                       # whatever arrived during setup
        print("  setup done (%.1fs, %d packets received during setup, %d wrong-way)"
              % (time.time() - t0, tally.packets, tally.wrong_total()), flush=True)
        if listen_s > 0:
            listen(c, tally, listen_s, t0)
        to_check = ([] if listen_only else
                    [k for k in c.chips if chip_selected(k, only_chips)])
        for i, chip_key in enumerate(to_check, 1):
            key = base.chip_key_to_string(chip_key)
            # flood already under way before this chip was even touched?
            during_flood = tally.wrong_total() >= FLOOD_PER_S
            pairs = [(chip_key, r) for r in BASE_REGISTERS]
            ok, diff = c.enforce_registers(pairs, timeout=timeout, n=n, n_verify=n_verify)
            readbacks = tally.drain(c)
            if ok:
                passed.append(chip_key)
                progress(i, len(to_check), key, t0, tally, "ok")
            else:
                regs = diff.get(chip_key, {})
                failures[key] = ((FLOOD_TAG if during_flood else "")
                                 + masked_tag(readbacks, key, regs)
                                 + "write: " + describe_reads(regs) + " | "
                                 + describe_directions(readbacks, key, regs))
                progress(i, len(to_check), key, t0, tally, "FAIL " + failures[key])

        if hold_s > 0 and passed:
            time.sleep(hold_s)
            for chip_key in passed:
                pairs = [(chip_key, r) for r in BASE_REGISTERS]
                ok, diff = c.verify_registers(pairs, timeout=timeout, n=n_verify)
                readbacks = tally.drain(c)
                if not ok:
                    key = base.chip_key_to_string(chip_key)
                    regs = diff.get(chip_key, {})
                    failures[key] = (masked_tag(readbacks, key, regs)
                                     + "lost after %gs: " % hold_s
                                     + describe_reads(regs) + " | "
                                     + describe_directions(readbacks, key, regs))
                    print("  LOST %-8s %s" % (key, failures[key]), flush=True)
        n_chips = len(to_check)
    finally:
        try:
            c.io.cleanup()
        except Exception:
            pass
    return failures, n_chips, tally


def classify(fail_count, rounds):
    """Label one chip from how many rounds it failed.

    Returns one of "dead", "flaky" or "ok". "dead" chips are listed as
    candidates to leave out of a new hydra network.
    """
    # Conservative: excluding a chip can cut off the chips behind it on its
    # UART, so only call it dead if it failed every round (or all but one when
    # there are enough rounds for a single lucky pass to be meaningful).
    if fail_count == 0:
        return "ok"
    if fail_count == rounds or (rounds >= 5 and fail_count >= rounds - 1):
        return "dead"
    return "flaky"


def describe_first_wrong(first_wrong):
    lines = []
    for t, uart, chip, name, reg, data in first_wrong:
        what = name if reg is None else "%s reg %s data %s" % (name, reg, data)
        lines.append("    %6.2fs  UART %s  chip %3s  %s" % (t, uart, chip, what))
    return "\n".join(lines)


def main(controller_config, rounds, timeout, n, n_verify, hold_s, chips=None,
         listen_s=0, listen_only=False, clk_ctrl=None):
    if clk_ctrl is not None:
        # In memory only, for this run: base.main reads base._default_clk_ctrl
        # each time it is called. base.py on disk is not touched, and the next
        # GUI job's hard reset puts the chips and PACMAN back to normal speed.
        normal = base._default_clk_ctrl
        base._default_clk_ctrl = clk_ctrl
        print("link speed for THIS RUN ONLY: clk_ctrl %d (clock ratio %d); "
              "base.py default stays clk_ctrl %d (ratio %d)"
              % (clk_ctrl, base.clk_ctrl_2_clk_ratio_map[clk_ctrl],
                 normal, base.clk_ctrl_2_clk_ratio_map[normal]))
    only_chips = ({int(x) for x in chips.split(",") if x.strip()}
                  if chips else None)
    if only_chips:
        print("checking only chip IDs:", sorted(only_chips))
    if listen_only and listen_s <= 0:
        listen_s = 60
    history = defaultdict(list)      # chip -> [(round, label), ...]
    data_total = defaultdict(int)    # chip -> data packets seen, all rounds
    wrong_way_total = Counter()
    wrong_uart_total = Counter()
    wrong_detail_total = Counter()
    real_total = echo_total = 0
    n_chips = 0
    for rnd in range(1, rounds + 1):
        print("\n=== round %d/%d ===" % (rnd, rounds), flush=True)
        t0 = time.time()
        failures, n_chips, tally = run_round(
            controller_config, timeout, n, n_verify, hold_s, only_chips,
            listen_s, listen_only)
        for key, label in sorted(failures.items()):
            history[key].append((rnd, label))
        for key, cnt in tally.data.items():
            data_total[key] += cnt
        wrong_way_total.update(tally.wrong_way)
        wrong_uart_total.update(tally.wrong_by_uart)
        wrong_detail_total.update(tally.wrong_detail)
        real_total += tally.real_replies
        echo_total += tally.echoes
        if tally.first_wrong:
            print("  first wrong-way packets this round (time since setup started):")
            print(describe_first_wrong(tally.first_wrong))
            print("  wrong-way packets by UART this round: %s"
                  % dict(sorted(tally.wrong_by_uart.items(), key=lambda kv: str(kv[0]))))
        elapsed = time.time() - t0
        print("  round %d: %d/%d chips failed, %d real replies, %d echoes, "
              "%d packets in total (%.0f per second) (%.1fs)"
              % (rnd, len(failures), n_chips, tally.real_replies, tally.echoes,
                 tally.packets, tally.packets / max(elapsed, 1e-9), elapsed),
              flush=True)

    print("\n=== packet direction ===")
    print("  config replies travelling toward the PACMAN (real): %d" % real_total)
    print("  config 'replies' travelling away from it (echoes):  %d" % echo_total)
    if wrong_way_total:
        print("  all packets travelling the wrong way, by type: %s"
              % dict(wrong_way_total.most_common()))
        print("  ... by the UART they arrived on: %s"
              % dict(sorted(wrong_uart_total.items(), key=lambda kv: str(kv[0]))))
        print("  ... most common (UART, chip ID, type, register):")
        for (uart, chip, name, reg), cnt in wrong_detail_total.most_common(12):
            print("    UART %s  chip %3s  %-12s reg %-4s  %d"
                  % (uart, chip, name, "-" if reg is None else reg, cnt))
    if echo_total:
        print("  -> our own read requests are coming back to the PACMAN. Any"
              " register 'reading 0' with an echo{0:..} entry is an echo, not"
              " the chip's real value.")
    else:
        print("  -> no echoes: the 0 readbacks are real replies (or no reply).")

    print("\n=== data packets received during configuration ===")
    if data_total:
        top = sorted(data_total.items(), key=lambda kv: -kv[1])[:15]
        for key, cnt in top:
            print("  %-8s %d" % (key, cnt))
    else:
        print("  none (no chip was sending data while being configured)")

    print("\n=== summary over %d rounds, %d chips ===" % (rounds, n_chips))
    if n_chips == 0:
        print("No chips checked (listen only).")
        return
    if not history:
        print("Every chip passed every round.")
        return
    per_uart = defaultdict(int)
    groups = defaultdict(list)
    for key in sorted(history, key=lambda k: [int(x) for x in k.split("-")]):
        fails = history[key]
        if all(lbl.startswith(FLOOD_TAG) for _rnd, lbl in fails):
            label = "only failed during a flood (no verdict)"
        elif all(MASKED in lbl for _rnd, lbl in fails):
            label = "masked by echoes (configured fine)"
        else:
            label = classify(len(fails), rounds)
        groups[label].append(key)
        per_uart[key.split("-")[1]] += 1
        print("  %-8s failed %d/%d  [%s]  last: %s"
              % (key, len(fails), rounds, label, fails[-1][1]))
    print("\nfailing chips per UART:", dict(sorted(per_uart.items())))
    for label in ("dead", "flaky", "masked by echoes (configured fine)",
                  "only failed during a flood (no verdict)"):
        if groups.get(label):
            print("%s: %s" % (label, " ".join(groups[label])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--controller_config", required=True,
                        help="hydra network JSON")
    parser.add_argument("--rounds", type=int, default=5,
                        help="full setup + check cycles (default 5)")
    parser.add_argument("--timeout", type=float, default=0.1,
                        help="readback timeout per try, s (base.py uses 0.1)")
    parser.add_argument("--n", type=int, default=10,
                        help="write retries per chip (base.py uses 10)")
    parser.add_argument("--n_verify", type=int, default=10,
                        help="readback retries per chip (base.py uses 10)")
    parser.add_argument("--hold_s", type=float, default=5.0,
                        help="wait before re-reading passing chips; 0 to skip")
    parser.add_argument("--chips", default=None,
                        help="only check these chip IDs, e.g. 11,21,22,31,32 "
                             "(setup still configures the whole network)")
    parser.add_argument("--listen_s", type=int, default=0,
                        help="after setup, send nothing for this many seconds and "
                             "print what arrives each second (default 0 = skip)")
    parser.add_argument("--clk_ctrl", type=int, choices=[1, 2, 3], default=None,
                        help="link speed for this run only: 1 = normal (ratio 20), "
                             "2 = half (ratio 40), 3 = quarter (ratio 80). "
                             "Does not change base.py")
    parser.add_argument("--listen_only", action="store_true",
                        help="listen (60 s unless --listen_s is given), then stop "
                             "without checking any chips")
    main(**vars(parser.parse_args()))
