"""29.97 drop-frame timecode arithmetic for cut-handoff pairs.

A handoff sheet writes one programme cell and one source-reel cell as
29.97 drop-frame clocks (``HH:MM:SS:FF``).  Drop-frame numbering skips frame
labels 0 and 1 at the start of every minute whose number is not a multiple of
ten.  These helpers turn a written label into a zero-based index on the
continuous 29.97 frame sequence and back, and expose the two labels that
straddle a drop jump when a sheet writes a skipped number.
"""

from dataclasses import dataclass
from fractions import Fraction

#: Exact 29.97 fps rate (30000/1001).
TC_RATE = Fraction(30000, 1001)
#: The HH:MM:SS:FF counter advances 30 frame ticks per displayed second.
COUNTER_RATE = 30
MAX_HOURS = 99

#: Actual 29.97 frames in a ten-minute drop-frame block: 18000 counter ticks
#: minus the 18 dropped labels (two in each of minutes 1..9 of the block).
BLOCK_FRAMES = 10 * 60 * COUNTER_RATE - 18


@dataclass(frozen=True)
class Timecode:
    """A parsed ``HH:MM:SS:FF`` label.

    ``frame_index`` is the zero-based frame on the continuous 29.97 sequence
    obtained with the SMPTE drop correction.  For a label that the drop
    pattern skips (``00:01:00:00`` / ``00:01:00:01``), that value is the raw
    counter minus the correction and is not itself a valid displayed label;
    :func:`jump_windows` supplies the two real frames around the jump.
    """

    text: str
    hours: int
    minutes: int
    seconds: int
    frames: int
    drop: bool = True

    @property
    def total_minutes(self):
        return self.hours * 60 + self.minutes

    @property
    def tc_count(self):
        """Raw 30-ticks-per-second counter value of the written tuple."""
        return ((self.hours * 3600 + self.minutes * 60 + self.seconds) * COUNTER_RATE
                + self.frames)

    @property
    def drop_offset(self):
        """Number of frame labels dropped before this minute."""
        minutes = self.total_minutes
        return 2 * (minutes - minutes // 10)

    @property
    def frame_index(self):
        return self.tc_count - self.drop_offset

    @property
    def is_dropped_label(self):
        """True when the written tuple is one of the two skipped labels."""
        minutes = self.total_minutes
        return (minutes > 0 and minutes % 10 != 0 and self.seconds == 0
                and self.frames in (0, 1))


def index_of(hours, minutes, seconds, frames):
    """Drop-frame corrected zero-based index for an explicit tuple."""
    total_minutes = hours * 60 + minutes
    counter = ((hours * 3600 + minutes * 60 + seconds) * COUNTER_RATE + frames)
    return counter - 2 * (total_minutes - total_minutes // 10)


def parse_timecode(value, drop=True):
    """Parse a drop-frame timecode string.

    Accepts ``HH:MM:SS:FF`` and the semicolon notation ``HH:MM:SS;FF`` (the
    semicolon marks drop-frame and is honoured even when ``drop`` is false).
    Three fields are read as ``HH:MM:SS`` with frame 0.  Full-width colons are
    accepted for sheets produced by spreadsheets in other locales.
    """
    if isinstance(value, Timecode):
        return value
    if type(value) is not str:
        raise ValueError("Timecode must be text such as 00:00:00:02.")
    text = value.strip().replace("：", ":").replace(";", ":")
    if not text:
        raise ValueError("A timecode is empty.")
    parts = text.split(":")
    if len(parts) not in (3, 4):
        raise ValueError(f"Timecode {value!r} needs HH:MM:SS:FF.")
    try:
        numbers = [int(part) for part in parts]
    except ValueError as error:
        raise ValueError(f"Timecode {value!r} has non-numeric fields.") from error
    if len(numbers) == 3:
        hours, minutes, seconds = numbers
        frames = 0
    else:
        hours, minutes, seconds, frames = numbers
    if not (0 <= hours <= MAX_HOURS and 0 <= minutes < 60 and 0 <= seconds < 60
            and 0 <= frames < COUNTER_RATE):
        raise ValueError(
            f"Timecode {value!r} is out of range (HH 0–{MAX_HOURS}, MM/SS 0–59, FF 0–29).")
    return Timecode(str(value).strip(), hours, minutes, seconds, frames,
                    drop=bool(drop) or (";" in str(value)))


#: Common alias used by callers that think in terms of parsing.
parse_tc = parse_timecode


def df_label(index):
    """Return the canonical drop-frame label for a zero-based 29.97 index."""
    if type(index) is not int or index < 0:
        raise ValueError("A frame index must be a non-negative integer.")
    block, within = divmod(index, BLOCK_FRAMES)
    for offset in range(10):
        minute = block * 10 + offset
        dropped_minute = minute > 0 and minute % 10 != 0
        count = COUNTER_RATE * 60 - (2 if dropped_minute else 0)
        if within >= count:
            within -= count
            continue
        if dropped_minute:
            # Labels 00:00 and 00:01 do not exist: the minute opens at :02,
            # giving 28 labels in second 0, then 30 labels in each second 1..59.
            if within < 28:
                seconds, frames = 0, within + 2
            else:
                second_index, frames = divmod(within - 28, COUNTER_RATE)
                seconds = second_index + 1
        else:
            seconds, frames = divmod(within, COUNTER_RATE)
        hours, minutes = divmod(minute, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}:{frames:02d}"
    raise ValueError(f"Cannot label frame index {index}.")


def jump_windows(tc):
    """Candidate frame indices for a code sitting on a drop jump.

    Returns ``((index, reason), ...)``.  A normal valid label is unambiguous and
    yields its corrected index alone.  A skipped label (``MM:00:00`` /
    ``MM:00:01`` in a dropping minute) yields the two real frames that straddle
    the jump: the last label of the preceding minute and the first label after
    the skipped numbers.  Callers must keep both rather than guessing.
    """
    if not isinstance(tc, Timecode):
        tc = parse_timecode(tc)
    if not tc.is_dropped_label:
        return ((tc.frame_index, "canonical"),)
    jump_minute = tc.total_minutes
    before_hours, before_minutes = divmod(jump_minute - 1, 60)
    before = index_of(before_hours, before_minutes, 59, 29)
    after_hours, after_minutes = divmod(jump_minute, 60)
    after = index_of(after_hours, after_minutes, 0, 2)
    return ((before, "drop-before"), (after, "drop-after"))


def candidate_indices(tc):
    """All retained 29.97 frame indices for a written code (one or two)."""
    return jump_windows(tc)
