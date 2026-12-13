import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from nip import brief, cli, ideas
from nip.commands import apply_cut_edits, apply_overrides, build_edit, drop_loops, kept_ranges, made_up, respell, silences, timeline, unmarked


def script(text):
    """Fake word timestamps: words take 0.3s with 0.05s gaps; "/" is a 2s pause."""
    words, t = [], 0.0
    for tok in text.split():
        if tok == "/":
            t += 2.0
            continue
        words.append({"w": tok, "start": round(t, 2), "end": round(t + 0.3, 2)})
        t += 0.35
    return words, t + 1


def summary(text):
    words, dur = script(text)
    e = build_edit(words, dur)
    return [(t["group"], t["take"], t["keep"]) for t in e["takes"]], e


class Commands(unittest.TestCase):
    def test_no_takes_keeps_everything(self):
        takes, e = summary("just some gameplay footage here")
        self.assertEqual(takes, [(0, 0, True)])
        self.assertEqual(e["cuts"], [])

    def test_last_take_wins_and_preroll_dropped(self):
        takes, _ = summary("setting up / Take one. / hello world / Take two. / hello world again")
        self.assertEqual(takes, [(0, 0, False), (1, 1, False), (1, 2, True)])

    def test_scratch_that_take_two_stays_in_same_section(self):
        takes, _ = summary("/ Take one. / hello oops / scratch that, / Take two. / hello world / Take one. / next part")
        self.assertEqual(takes, [(1, 1, False), (1, 2, True), (2, 1, True)])

    def test_reset_without_numbers(self):
        takes, _ = summary("first try / reset / second try works")
        self.assertEqual([k for *_, k in takes], [False, True])

    def test_take_in_normal_speech_is_ignored(self):
        takes, _ = summary("you take two steps forward and reset the board")
        self.assertEqual(takes, [(0, 0, True)])

    def test_best_take_overrides_last(self):
        takes, _ = summary("/ Take one. / great line / NIP best take / Take two. / worse line")
        self.assertEqual(takes, [(1, 1, True), (1, 2, False)])

    def test_nip_description_tag_mark_pending(self):
        _, e = summary("NIP, this is playing Linderball with a big group / "
                       "gameplay / NIP tag funny / more / NIP mark that / NIP make it louder / end")
        self.assertEqual(e["description"], "playing linderball with a big group")
        self.assertEqual(e["tags"], ["funny"])
        self.assertEqual(len(e["markers"]), 1)
        self.assertEqual(e["pending"][0]["text"], "make it louder")

    def test_saying_how_a_video_sorts(self):
        for said, tags, reusable in (("NIP, this video is gameplay.", ["gameplay"], True), ("NIP, this video is game play and throwing.", ["gameplay", "throwing"], True),
                                     ("NIP, this video is funny.", ["funny"], None), ("NIP, this video is a talking head.", ["talking head"], False),
                                     ("NIP, this video is non-reusable.", [], False), ("NIP, not reusable.", [], False), ("NIP, one-off.", [], False),
                                     ("NIP, reusable.", [], True), ("NIP, throwing.", ["throwing"], True), ("NIP, this footage is reusable and funny.", ["funny"], True)):
            _, e = summary(f"gameplay / {said} / end")
            self.assertEqual((e["video_tags"], e["reusable"], e["pending"]), (tags, reusable, []), said)
        _, e = summary("NIP, tag gameplay / end")
        self.assertEqual((e["tags"], e["video_tags"], e["reusable"]), (["gameplay"], [], True))
        _, e = summary("NIP, this video is about how we print all of our balls / end")  # a sentence, not a label
        self.assertEqual((e["video_tags"], e["reusable"], len(e["pending"])), ([], None, 1))

    def test_nip_instruction_stops_at_pause(self):
        _, e = summary("NIP, this is a test / this is narration")
        self.assertEqual(e["description"], "a test")

    def test_instruction_stops_at_sentence_end(self):
        _, e = summary("NIP. Pause. more words / NIP, this is a test. Not part of it")
        self.assertEqual(e["description"], "a test")
        self.assertEqual(e["pending"], [])

    def test_numbered_clips_highlight_note_cut_everything(self):
        words, dur = script("NIP, this is couch day. / setup chatter / NIP, cut everything up to here / "
                            "NIP, clip one, tossing on the couch. / talk talk / NIP, that was plant talk / "
                            "NIP, clip two, bouncing off the table. I'm sorry / slip / NIP, clipped the last 10 seconds")
        e = build_edit(words, dur)
        self.assertEqual(e["description"], "couch day")
        self.assertEqual([(t["name"], t["keep"]) for t in e["takes"]],
                         [(None, False), ("tossing on the couch", True), ("bouncing off the table", True)])
        self.assertEqual(e["notes"][0]["text"], "that was plant talk")
        self.assertIn("cut everything", [c["why"] for c in e["cuts"]])
        hl = e["markers"][0]
        self.assertEqual((hl["t"], hl["end"]), (e["takes"][2]["start"], words[-6]["start"]))  # clamped to clip start

    def test_cut_that_removes_since_last_nip(self):
        words, dur = script("good sentence / NIP / bad sentence / still bad NIP cut that / more good")
        e = build_edit(words, dur)
        pieces = kept_ranges(e["takes"][0], e["cuts"])
        spoken = lambda a, b: [w["w"] for w in words if w["start"] >= a and w["end"] <= b]
        kept = [w for a, b in pieces for w in spoken(a, b)]
        self.assertEqual(kept, ["good", "sentence", "more", "good"])

    def test_nip_prefixed_takes_scrap_and_best(self):
        takes, _ = summary("NIP take one / hello I'm NIP scrap that / NIP take two / good / "
                           "NIP take three / worse / NIP tag that as the best one / NIP take one / next")
        self.assertEqual(takes, [(1, 1, False), (1, 2, False), (1, 3, True), (2, 1, True)])

    def test_new_clip_groups_takes_by_name(self):
        _, e = summary("intro / NIP new clip curve throw / throwing / NIP take two / throw / "
                       "NIP take two / again / NIP take three / last / NIP best one / "
                       "NIP new clip / just one try")
        self.assertEqual([(t["name"], t["take"], t["keep"]) for t in e["takes"]],
                         [(None, 0, False), ("curve throw", 1, False), ("curve throw", 2, False),
                          ("curve throw", 2, False), ("curve throw", 3, True), (None, 1, True)])

    def test_try_again_cuts_back_to_last_pause(self):
        words, dur = script("good line / bad line / NIP let me try that again / good line two")
        e = build_edit(words, dur)
        pieces = kept_ranges(e["takes"][0], e["cuts"])
        kept = [w["w"] for a, b in pieces for w in words if w["start"] >= a and w["end"] <= b]
        self.assertEqual(kept, ["good", "line", "good", "line", "two"])

    def test_pause_resume_and_cut_silence(self):
        words, dur = script("NIP take one / NIP cut the silence / one / / / two NIP pause / waiting / "
                            "NIP resume three / / / NIP pause and cut the silence at the end / gone")
        e = build_edit(words, dur)
        pieces = kept_ranges(e["takes"][-1], e["cuts"])
        kept = [w["w"] for a, b in pieces for w in words if w["start"] >= a and w["end"] <= b]
        self.assertEqual(kept, ["one", "two", "three"])
        self.assertLess(sum(b - a for a, b in pieces), 3)  # the 3.6s gap after "one" was shortened
        self.assertEqual(e["pending"], [])

    def test_bare_nip_divider_cut_and_tag(self):
        words, dur = script("keep this / NIP / bad stuff here / NIP cut to the last nip / "
                            "good stuff / NIP / great bit / NIP tag that as a good clip / end NIP keep")
        e = build_edit(words, dur)
        kept = [w["w"] for a, b in kept_ranges(e["takes"][0], e["cuts"]) for w in words
                if w["start"] >= a and w["end"] <= b]
        self.assertEqual(kept, ["keep", "this", "good", "stuff", "great", "bit", "end"])
        self.assertEqual([m["label"] for m in e["markers"]], ["divider", "divider", "good clip", "keep"])
        self.assertEqual([m["label"] for m in build_edit(*script("one / NIP split / two"))["markers"]], ["divider"])
        self.assertEqual((e["markers"][2]["t"], e["markers"][2]["end"]), (words[14]["end"], words[17]["start"]))
        self.assertEqual(e["markers"][3]["t"], words[-4]["end"])  # "NIP keep" starts after the previous NIP command
        self.assertEqual(e["pending"], [])
        # three tiers: what's neither cut nor marked keep is unmarked
        left = unmarked(apply_cut_edits(e, [], [], [{"start": 0.0, "end": words[1]["end"]}]))
        said = [[w["w"] for w in words if a <= w["start"] and w["end"] <= b] for a, b in left]
        self.assertEqual([x for x in said if x], [["good", "stuff"]])  # the rest is the test's silent pauses

    def test_made_up_words_from_silence_are_caught(self):
        seg = lambda text, p: [{"w": w, "start": 0, "end": 0, "p": p} for w in text.split()]
        self.assertTrue(made_up(seg("Wohnung take 30 plano runner", 0.0)))  # what Whisper said over silent B-roll
        self.assertTrue(made_up(seg("Thank you.", 0.52)))  # a stock phrase, said unclearly
        self.assertFalse(made_up(seg("Thank you.", 0.95)))  # said clearly, it stays
        self.assertFalse(made_up(seg("Hey, my name is Ryan.", 0.87)))
        self.assertFalse(made_up(seg("NIP cut", 0.2)))  # voice commands always stay
        words = lambda text: [{"w": w, "start": i, "end": i + 0.5} for i, w in enumerate(text.split())]
        said = lambda ws: " ".join(w["w"] for w in ws)
        kept, loops = drop_loops(words("you can see the " + "old " * 12 + "system"))
        self.assertEqual((said(kept), len(loops)), ("you can see the system", 12))
        kept, _ = drop_loops(words("in the room. " + "So, you can get the rest. " * 4 + "end"))
        self.assertEqual(said(kept), "in the room. end")
        retake = "In here I always have a... In here I always have a... bamboo"
        self.assertEqual(said(drop_loops(words(retake))[0]), retake)  # said twice stays
        self.assertEqual(said(drop_loops(words("no no no"))[0]), "no no no")

    def test_timeline_lists_clips_and_their_silences(self):
        import nip.brief as brief
        import nip.cli as cli
        w = lambda text, a, b: {"w": text, "start": a, "end": b}
        words = [w("hello", 1, 2), w("Keep.", 9, 10), w("So", 40, 41), w("then", 41, 42)]
        self.assertEqual(silences(words, 10, 45), [[10, 40], [42, 45]])  # the cut command before 10 doesn't count
        self.assertEqual(silences(words, 0.5, 1.5), [])  # under a second isn't marked
        take = {"start": 0, "end": 50, "keep": True, "at": 0, "group": 0, "take": 0, "why": ""}
        edit = {"takes": [take], "cuts": [{"start": 8, "end": 10, "why": "nip"}], "markers": [], "pending": []}
        clip = {"duration": 50.0, "words": words, "edit": edit, "my_keeps": [{"start": 0, "end": 8}]}
        e = cli.decisions(clip)
        got = [(s["gap"], s["keep"], s["a"], s["b"], s["silences"]) for s in timeline(e, 50.0, words)]
        self.assertEqual(got, [(False, True, 0, 8, [[0, 1], [2, 8]]), (True, False, 8, 10, [[8, 9]]),
                               (False, False, 10, 50, [[10, 40], [42, 50]])])
        said = brief.notes_prompt(clip, [{"id": 1, "t": None, "text": "cut long silences at the start of clips"}])
        self.assertIn('clip 10.00-50.00 unmarked name="" silences=10.00-40.00,42.00-50.00', said)
        self.assertIn("9.00-10.00 Keep. (cut)", said)  # NIP can't mistake a cut command for the clip's first word
        # two names side by side stay two clips
        clip["labels"] = [{"start": 10, "end": 20, "text": "a"}, {"start": 20, "end": 30, "text": "b"}]
        self.assertEqual([s["a"] for s in timeline(cli.decisions(clip), 50.0) if not s["gap"]], [0, 10, 20, 30])

    def test_keep_brings_back_cut_footage_and_merge_joins_clips(self):
        import nip.cli as cli
        words, _ = script("one two three")
        take = {"start": 2, "end": 50, "keep": True, "at": 2, "group": 1, "take": 1, "why": ""}
        dropped = {"start": 0, "end": 2, "keep": False, "at": 0, "group": 0, "take": 0, "why": "before"}
        edit = {"takes": [dropped, take], "cuts": [{"start": 10, "end": 20, "why": "nip cut"}],
                "markers": [{"t": 15, "label": "divider"}], "pending": []}
        clip = {"duration": 50.0, "words": [], "edit": edit}
        kept = lambda: [(s["a"], s["b"]) for s in timeline(cli.decisions(clip), 50.0) if not s["gap"]]
        self.assertEqual(kept(), [(2, 10), (20, 50)])
        cli.add_cut(clip, 12, 14, "my_keeps")  # part of a voice cut comes back
        self.assertEqual(kept(), [(2, 10), (12, 14), (20, 50)])
        self.assertEqual([(c["start"], c["end"], c["orig"]) for c in cli.decisions(clip)["cuts"]], [(10, 12, 10), (14, 20, 10)])
        cli.add_cut(clip, 12, 13)  # the newest mark wins: cut it again
        self.assertEqual(kept(), [(2, 10), (13, 14), (20, 50)])
        cli.add_cut(clip, 0.5, 1, "my_keeps")  # footage in a dropped take too
        self.assertEqual(kept()[0], (0.5, 1))
        self.assertEqual([t["keep"] for t in cli.decisions(clip)["takes"]].count(True), 2)
        # a selection stopping just short of the footage beside it closes the sliver: "run" straddled a cut's edge
        take2 = {**take, "start": 0, "at": 0}
        run = {"w": "run", "start": 9.5, "end": 10.16}
        sliver = {"duration": 50.0, "words": [run, {"w": "a", "start": 10.16, "end": 10.3}, {"w": "um", "start": 19.7, "end": 19.8}],
                  "edit": {**edit, "takes": [take2], "markers": []}}
        cli.add_cut(sliver, 10.16, 19.6, "my_keeps")
        pieces = lambda c: [(s["a"], s["b"]) for s in timeline(cli.decisions(c), 50.0) if not s["gap"]]
        self.assertEqual(pieces(sliver), [(0, 10), (10, 19.6), (20, 50)])  # no gap on the left; "um", a whole word, stays cut on the right
        real = {"duration": 50.0, "words": [], "edit": {**edit, "takes": [take2], "cuts": [{"start": 10, "end": 10.3, "why": "cut by you"}], "markers": []}}
        cli.add_cut(real, 10.4, 12, "my_keeps")  # keeping footage that wasn't cut leaves a real short cut alone
        self.assertEqual(pieces(real)[:2], [(0, 10), (10.3, 12)])
        # an old keep under a cut stays cut: only new marks bring footage back
        old = {"duration": 50.0, "words": [], "edit": edit, "my_keeps": [{"start": 25, "end": 35}], "my_cuts": [{"start": 28, "end": 30}]}
        self.assertIn((28, 30, "cut by you"), [(c["start"], c["end"], c["why"]) for c in cli.decisions(old)["cuts"]])
        # merge: the cut between comes back, the spoken divider inside goes, keep and name carry over
        clip = {"duration": 50.0, "words": [], "edit": edit, "labels": [{"start": 2, "end": 10, "text": "intro"}]}
        cli.add_cut(clip, 2, 10, "my_keeps")
        cli.merge(clip, 2, 50, "intro")
        e = cli.decisions(clip)
        got = [(s["a"], s["b"], s["keep"]) for s in timeline(e, 50.0) if not s["gap"]]
        self.assertEqual((got, e["splits"], e["labels"]), ([(2, 50, True)], [], [{"start": 2.0, "end": 50.0, "text": "intro"}]))
        # keeps side by side are one clip; a name still divides
        clip = {"duration": 50.0, "words": [], "edit": {**edit, "cuts": [], "markers": []}}
        cli.add_cut(clip, 2, 10, "my_keeps")
        cli.add_cut(clip, 10, 20, "my_keeps")
        self.assertEqual(kept()[0], (2, 20))
        clip["labels"] = [{"start": 2, "end": 10, "text": "a"}]
        self.assertEqual(kept()[:2], [(2, 10), (10, 20)])

    def test_vocabulary_fixes_spellings(self):
        import nip.cli as cli
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cli, "VOCABULARY", Path(d) / "v.txt"):
            self.assertEqual(cli.vocabulary()[0], [])  # nothing of anyone's until they add it
            cli.VOCABULARY.write_text("# a comment\nLinderball\nLinderball.com\nBambu Lab\nNIP\n\nbamboo lab = Bambu Lab # the printers\nbamboo = Bambu\nlinear ball = Linderball\n")
            written, spellings = cli.vocabulary()
        self.assertEqual(written, ["Linderball", "Linderball.com", "Bambu Lab", "NIP", "Bambu"])
        words = [{"w": w, "start": i, "end": i + 0.5} for i, w in enumerate(
            "the Linder ball, from linear ball at linderball.com on a bamboo lab. or Bamboo printer nip, cut".split())]
        fixed = respell(words, spellings)
        self.assertEqual(" ".join(w["w"] for w in fixed),
                         "the Linderball, from Linderball at Linderball.com on a Bambu Lab. or Bambu printer NIP, cut")
        self.assertEqual((fixed[1]["start"], fixed[1]["end"]), (1, 2.5))  # one word now spans both
        self.assertEqual(respell(fixed, spellings), fixed)  # already right stays right
        self.assertEqual(build_edit(fixed, 20)["cuts"], build_edit(words, 20)["cuts"])  # voice commands still work

    def test_command_words_are_cut(self):
        words, dur = script("/ Take one. / hello")
        e = build_edit(words, dur)
        kept = kept_ranges(e["takes"][-1], e["cuts"])
        self.assertTrue(all(a >= words[1]["end"] for a, _ in kept))


class Brief(unittest.TestCase):
    def clips(self):
        words, dur = script("NIP take one / Linderballs are great. They bounce / um / and you can play anywhere")
        return [{"stem": "v", "words": words, "duration": dur, "edit": build_edit(words, dur)}]

    def test_phrases_skip_commands_and_split_at_pauses(self):
        from nip.brief import phrases
        self.assertEqual([p["text"] for p in phrases(self.clips())],
                         ["Linderballs are great.", "They bounce", "um", "and you can play anywhere"])

    def test_labelled_clips_can_be_picked_whole(self):
        from nip.brief import phrases, pieces, prompt
        clips = self.clips()
        clips[0]["edit"]["labels"] = [{"start": 4.0, "end": 9.0, "text": "slow motion throw"}]
        phs = phrases(clips)
        self.assertEqual((phs[-1]["id"], phs[-1]["text"]), (5, "slow motion throw"))
        self.assertIn("[5] v 4.0s (5.0s) kept CLIP: slow motion throw", prompt("b", phs))
        self.assertEqual(pieces([5], phs, {"v": 20.0}), [{"stem": "v", "start": 3.9, "end": 9.25}])

    def test_ask_checks_claudes_picks(self):
        from types import SimpleNamespace
        from nip import brief
        calls = []

        def create(**kw):
            calls.append(kw)
            text = json.dumps({"title": "Why", "note": "n", "phrases": [4, 1, 1, 99]})  # dupe and unknown id
            return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)])
        client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
        out = brief.ask("30 seconds on why they're great", self.clips(), client=client)
        self.assertEqual(calls[0]["model"], "claude-opus-5-5")
        self.assertIn("[1] v", calls[0]["messages"][0]["content"])
        phs = brief.phrases(self.clips())
        self.assertEqual([(p["start"], p["end"]) for p in out["pieces"]],
                         [(round(phs[3]["start"] - 0.1, 2), round(phs[3]["end"] + 0.25, 2)),
                          (round(phs[0]["start"] - 0.1, 2), round(phs[0]["end"] + 0.25, 2))])


class BriefPieces(unittest.TestCase):
    def test_overlapping_neighbours_merge_instead_of_repeating(self):
        from nip.brief import pieces
        phs = [{"id": 1, "stem": "v", "start": 10.0, "end": 20.0}, {"id": 2, "stem": "v", "start": 20.1, "end": 30.0},
               {"id": 3, "stem": "v", "start": 50.0, "end": 55.0}]
        self.assertEqual(pieces([1, 2, 3], phs, {"v": 60}),
                         [{"stem": "v", "start": 9.9, "end": 30.25}, {"stem": "v", "start": 49.9, "end": 55.25}])


class BriefViaClaudeCode(unittest.TestCase):
    def run_cli(self, stdout):
        from types import SimpleNamespace
        from nip import brief
        words, dur = script("NIP take one / Linderballs are great. They bounce")
        clips = [{"stem": "v", "words": words, "duration": dur, "edit": build_edit(words, dur)}]
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(cmd=cmd, env=kw["env"], input=kw["input"])
            return SimpleNamespace(stdout=stdout, stderr="")
        with mock.patch("nip.brief.shutil.which", return_value="/usr/local/bin/claude"), \
                mock.patch("nip.brief.subprocess.run", fake_run), \
                mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-test"}):
            return brief.ask("short one", clips), seen

    def test_uses_the_plan_not_the_api_key(self):
        out, seen = self.run_cli(json.dumps({"is_error": False, "result": "",
                                             "structured_output": {"title": "T", "note": "n", "phrases": [2]}}))
        self.assertEqual(seen["cmd"][:2], ["claude", "-p"])
        self.assertNotIn("ANTHROPIC_API_KEY", seen["env"])  # a key would move the bill to the API
        self.assertIn("[1] v", seen["input"])
        self.assertEqual(seen["cmd"][seen["cmd"].index("--model"):][:4], ["--model", "opus", "--effort", "medium"])
        self.assertEqual((out["title"], len(out["pieces"])), ("T", 1))

    def test_signed_out_gives_a_clear_message(self):
        with self.assertRaisesRegex(RuntimeError, "/login"):
            self.run_cli(json.dumps({"is_error": True, "result": "Failed to authenticate: OAuth session expired"}))


class EditNotes(unittest.TestCase):
    def clip(self):
        words, dur = script("NIP take one / hello there um I mean hi / NIP take two / good one")
        return {"duration": dur, "words": words, "edit": build_edit(words, dur)}

    def test_ops_are_checked_before_applying(self):
        import nip.cli as cli
        from nip.brief import apply_ops
        clip = self.clip()
        first, second = cli.decisions(clip)["takes"]
        blank = {"start": 0, "end": 0, "at": 0, "time": 0, "name": ""}
        ops = [{**blank, "note": 1, "op": "cut", "start": 3.0, "end": 3.5},
               {**blank, "note": 1, "op": "keep", "at": first["at"]},
               {**blank, "note": 2, "op": "rename", "at": second["at"], "name": "Intro"},
               {**blank, "note": 3, "op": "cut", "start": 5.0, "end": 4.0},        # backwards
               {**blank, "note": 3, "op": "drop", "at": 999.0},                    # no such take
               {**blank, "note": 3, "op": "restore_cut", "start": 1.234},          # no such cut
               {**blank, "note": 3, "op": "delete_everything"}]
        errors = apply_ops(clip, ops)
        self.assertEqual(sorted(errors), [3])
        self.assertEqual(len(errors[3]), 4)
        e = cli.decisions(clip)
        self.assertIn({"start": 3.0, "end": 3.5, "why": "cut by you"}, e["cuts"])
        self.assertEqual([(t["keep"], t["name"]) for t in e["takes"]], [(True, "Intro"), (True, "Intro")])

    def test_notes_use_sonnet_and_only_nearby_words_on_long_videos(self):
        from types import SimpleNamespace
        from nip import brief
        words, dur = script(" ".join(f"w{i} /" if i % 20 == 19 else f"w{i}" for i in range(700)))
        clip = {"duration": dur, "words": words, "edit": build_edit(words, dur)}
        calls = []

        def create(**kw):
            calls.append(kw)
            text = json.dumps({"ops": [], "notes": [{"id": 1, "done": False, "summary": "s"}]})
            return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)])
        client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
        brief.plan_notes(clip, [{"id": 1, "t": 100.0, "text": "cut"}], client=client)
        self.assertEqual((calls[0]["model"], calls[0]["output_config"]["effort"]), ("claude-sonnet-5-5", "low"))
        sent = [w for w in words if f' {w["w"]}\n' in calls[0]["messages"][0]["content"]]
        self.assertTrue(sent and all(70 <= w["start"] <= 130 for w in sent))  # 30s either side of the note

    def test_notes_prompt_has_words_takes_and_notes(self):
        from nip.brief import notes_prompt
        text = notes_prompt(self.clip(), [{"id": 7, "t": 4.2, "text": "cut the um"}])
        self.assertIn("[7] at 4.20s: cut the um", text)
        self.assertIn(" um\n", text)
        self.assertIn("take at=", text)


class CutEdits(unittest.TestCase):
    def test_restore_voice_cuts_and_add_your_own(self):
        _, e = summary("NIP take one / hello there / NIP take two / again")
        first = e["cuts"][0]["start"]
        out = apply_cut_edits(e, [first], [{"start": 5.0, "end": 6.0}])
        self.assertNotIn(first, [c["start"] for c in out["cuts"]])
        self.assertEqual(out["cuts"][-1], {"start": 5.0, "end": 6.0, "why": "cut by you"})
        self.assertEqual(len(out["cuts"]), len(e["cuts"]))


class Overrides(unittest.TestCase):
    def test_hand_edits_match_by_original_start(self):
        _, e = summary("NIP new clip intro / one / NIP take two / two")
        a, b = e["takes"]
        out = apply_overrides(e, {str(a["start"]): {"keep": True, "end": a["end"] - 0.5, "name": "hello"},
                                  "999": {"keep": False}})  # 999: a take that no longer exists
        self.assertEqual([(t["keep"], t["name"], t.get("edited", False)) for t in out["takes"]],
                         [(True, "hello", True), (True, "hello", False)])
        self.assertEqual(out["takes"][0]["at"], a["start"])
        self.assertFalse(e["takes"][0]["keep"])  # the voice decisions are left as they were


class Viewer(unittest.TestCase):
    def test_serves_ranges_and_rejects_bad_requests(self):
        import threading
        import urllib.error
        import urllib.request
        import nip.cli as cli
        import nip.view as view
        with tempfile.TemporaryDirectory() as d:
            lib = Path(d) / "lib"
            (lib / "p" / "raw").mkdir(parents=True)
            (lib / "p" / "raw" / "v.mov").write_bytes(bytes(range(100)))
            words, dur = script("NIP take one / hello")
            cli.save(lib / "p" / "project.json", {"description": None, "tags": [], "clips": ["v"]})
            cli.save(lib / "p" / "v.nip.json", {"source": "v.mov", "duration": dur, "words": words,
                                                 "edit": build_edit(words, dur)})
            with mock.patch.object(cli, "LIBRARY", lib):
                server = view.ThreadingHTTPServer(("127.0.0.1", 0), view.Handler)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                url = f"http://127.0.0.1:{server.server_port}"

                def get(path, **headers):
                    return urllib.request.urlopen(urllib.request.Request(url + path, headers=headers))

                def post(path, body):
                    return urllib.request.urlopen(urllib.request.Request(
                        url + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}))

                # a video dropped on the page lands in the inbox; its twin in Downloads goes to the Trash
                put = lambda name, data: urllib.request.urlopen(urllib.request.Request(url + "/api/upload/" + name, data=data, method="PUT"))
                d2 = Path(d)
                with mock.patch.multiple(cli, INBOX=d2 / "inbox", TRASH=d2 / "bin"), mock.patch.object(view, "DOWNLOADS", d2 / "dl"):
                    (d2 / "dl").mkdir()
                    (d2 / "dl" / "c.mov").write_bytes(b"xyz")
                    put("c.mov", b"xyz")
                    put("c.mov", b"xy")
                    self.assertEqual(sorted(f.name for f in (d2 / "inbox").iterdir()), ["c 2.mov", "c.mov"])  # nothing overwritten, no .part left
                    self.assertEqual([f.name for f in (d2 / "bin").iterdir()], ["c.mov"])
                    for bad in ("notes.txt", "..%2Fx.mov"):
                        with self.assertRaises(urllib.error.HTTPError):
                            put(bad, b"x")
                r = get("/media/p/v.mov", Range="bytes=10-19")
                self.assertEqual((r.status, r.read()), (206, bytes(range(10, 20))))
                for bad in ("/media/p/..%2Fproject.json", "/media/../p/raw/v.mov", "/api/project/nope"):
                    with self.assertRaises(urllib.error.HTTPError) as cm:
                        get(bad)
                    self.assertEqual(cm.exception.code, 404)
                take = json.loads(get("/api/project/p").read())["clips"][0]["edit"]["takes"][-1]
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    post("/api/override/p/v", {"at": take["at"], "start": take["end"] + 1})
                self.assertEqual(cm.exception.code, 400)
                self.assertEqual(json.loads(get("/api/project/p").read())["stage"], "inbox")  # opened, and a rejected edit: still Inbox
                self.assertEqual(json.loads(post("/api/override/p/v", {"at": take["at"], "keep": False}).read())["stage"], "processing")
                self.assertFalse(cli.decisions(cli.load(lib / "p" / "v.nip.json"))["takes"][-1]["keep"])
                cut = cli.decisions(cli.load(lib / "p" / "v.nip.json"))["cuts"][0]
                post("/api/cuts/p/v", {"action": "restore", "start": cut["start"]})
                post("/api/cuts/p/v", {"action": "cut", "start": 1.0, "end": 1.5})
                self.assertEqual([c["why"] for c in cli.decisions(cli.load(lib / "p" / "v.nip.json"))["cuts"]], ["cut by you"])
                with self.assertRaises(urllib.error.HTTPError):
                    post("/api/cuts/p/v", {"action": "cut", "start": 2.0, "end": 1.0})
                plan = {"ops": [{"note": 1, "op": "cut", "start": 1.0, "end": 1.2, "at": 0, "time": 0, "name": ""}],
                        "notes": [{"id": 1, "done": True, "summary": "Cut the pause."}]}
                with mock.patch("nip.brief.plan_notes", return_value=plan) as planner:
                    post("/api/notes/p/v", {"action": "add", "t": 1.5, "text": "cut the pause"})
                    data = json.loads(post("/api/notes/p/v", {"action": "apply"}).read())
                self.assertEqual(planner.call_args[0][1][0]["text"], "cut the pause")
                note = data["clips"][0]["edit_notes"][0]
                self.assertEqual((note["status"], note["result"]), ("applied", "Cut the pause."))
                self.assertTrue(data["clips"][0]["can_undo"])
                data = json.loads(post("/api/notes/p/v", {"action": "undo"}).read())
                self.assertEqual(data["clips"][0]["edit_notes"][0]["status"], "pending")
                self.assertNotIn({"start": 1.0, "end": 1.2, "why": "cut by you"}, data["clips"][0]["edit"]["cuts"])
                # a note with no time is about the whole video; NIP sees it marked general, with every word
                data = json.loads(post("/api/notes/p/v", {"action": "add", "t": None, "text": "tighten it"}).read())
                general = data["clips"][0]["edit_notes"][-1]
                self.assertEqual((general["t"], general["status"]), (None, "pending"))
                self.assertIn(f'[{general["id"]}] general: tighten it', view.brief.notes_prompt(cli.load(lib / "p" / "v.nip.json"), [general]))
                post("/api/notes/p/v", {"action": "delete", "id": general["id"]})
                # undo and redo step through this video's hand edits
                mine = lambda d: ([c["start"] for c in d["clips"][0]["edit"]["cuts"] if c["why"] == "cut by you"],
                                  [k["start"] for k in d["clips"][0]["edit"]["keeps"] if k["why"] == "kept by you"])
                base = mine(json.loads(get("/api/project/p").read()))
                post("/api/cuts/p/v", {"action": "cut", "start": 3.0, "end": 3.2})
                after = mine(json.loads(post("/api/cuts/p/v", {"action": "keep", "start": 3.5, "end": 3.9}).read()))
                self.assertEqual(mine(json.loads(post("/api/cuts/p/v", {"action": "undo"}).read())), (after[0], base[1]))
                self.assertEqual(mine(json.loads(post("/api/cuts/p/v", {"action": "undo"}).read())), base)
                d2 = json.loads(post("/api/cuts/p/v", {"action": "redo"}).read())
                self.assertEqual((mine(d2), d2["clips"][0]["redo"]), ((after[0], base[1]), 1))
                # a video made by hand: its own pieces, cut and reordered, while the footage's edit stays as it was
                before = cli.decisions(cli.load(lib / "p" / "v.nip.json"))
                s = json.loads(post("/api/story/p/new", {"pieces": [{"stem": "v", "start": 0.5, "end": 2.0}]}).read())["stories"][-1]
                self.assertEqual((s["pieces"], s["note"]), ([{"stem": "v", "start": 0.5, "end": 2.0}], "Made by hand"))
                two = [{"stem": "v", "start": 1.2, "end": 2.0}, {"stem": "v", "start": 0.5, "end": 1.2}]
                s = json.loads(post(f"/api/story/p/{s['id']}", {"action": "update", "pieces": two, "title": "Mine"}).read())["stories"][-1]
                self.assertEqual((s["pieces"], s["title"]), (two, "Mine"))
                for bad in ([], [{"stem": "nope", "start": 0, "end": 1}], [{"stem": "v", "start": 2, "end": 1}], [{"stem": "v", "start": 0, "end": dur + 5}]):
                    with self.assertRaises(urllib.error.HTTPError):
                        post(f"/api/story/p/{s['id']}", {"action": "update", "pieces": bad})
                self.assertEqual(cli.decisions(cli.load(lib / "p" / "v.nip.json")), before)
                # its captions and music are saved with it, and the track can be heard in the page
                (Path(d) / "music").mkdir()
                (Path(d) / "music" / "song.mp3").write_bytes(b"ID3abc")
                with mock.patch.object(cli, "MUSIC", Path(d) / "music"):
                    fin = {"hook": "Watch this", "captions": False, "music": "song.mp3", "volume": 0.3}
                    s = json.loads(post(f"/api/story/p/{s['id']}", {"action": "update", "finish": fin}).read())["stories"][-1]
                    self.assertEqual((s["finish"], s["pieces"]), (fin, two))
                    self.assertEqual(get("/music/song.mp3").read(), b"ID3abc")
                    for bad in ({"music": "gone.mp3"}, {"volume": 2}, {"hook": "x" * 200}):
                        with self.assertRaises(urllib.error.HTTPError):
                            post(f"/api/story/p/{s['id']}", {"action": "update", "finish": bad})
                    with self.assertRaises(urllib.error.HTTPError):
                        get("/music/..%2Fp%2Fproject.json")
                cover = {"stem": "v", "at": 1.5, "text": "Look at this", "ok": True, "y": 0.3}
                s = json.loads(post(f"/api/story/p/{s['id']}", {"action": "update", "cover": cover}).read())["stories"][-1]
                self.assertEqual((s["cover"], s["finish"]["hook"]), (cover, "Watch this"))  # saved beside, not instead of, the rest
                for bad in ({**cover, "stem": "nope"}, {**cover, "at": dur + 9}, {**cover, "text": "x" * 200}, {**cover, "y": 0.99}):
                    with self.assertRaises(urllib.error.HTTPError):
                        post(f"/api/story/p/{s['id']}", {"action": "update", "cover": bad})
                self.assertEqual(json.loads(post("/api/cuts/p/v", {"action": "uncut", "start": 3.0}).read())["clips"][0]["redo"], 0)  # a new edit ends redo
                for act in ("undo", "undo", "redo", "redo"):
                    post("/api/cuts/p/v", {"action": act})
                with self.assertRaises(urllib.error.HTTPError):  # nothing left to redo
                    post("/api/cuts/p/v", {"action": "redo"})
                # split: a point that divides the footage, neither cut nor keep; S again removes it; Reset clears it
                data = json.loads(post("/api/cuts/p/v", {"action": "split", "start": 2.5}).read())
                self.assertEqual(data["clips"][0]["edit"]["splits"], [{"t": 2.5, "why": "split by you"}])
                with self.assertRaises(urllib.error.HTTPError):
                    post("/api/cuts/p/v", {"action": "split", "start": 99})
                data = json.loads(post("/api/cuts/p/v", {"action": "unsplit", "start": 2.5}).read())
                self.assertEqual(data["clips"][0]["edit"]["splits"], [])
                post("/api/cuts/p/v", {"action": "split", "start": 2.5})
                post("/api/cuts/p/v", {"action": "reset"})
                clip = cli.load(lib / "p" / "v.nip.json")
                self.assertEqual((cli.decisions(clip)["cuts"], clip.get("overrides")), (clip["edit"]["cuts"], None))
                self.assertEqual(cli.decisions(clip)["splits"], [])
                # describe a clip; Reset leaves descriptions alone; the library card counts the tiers
                keeps = lambda d: [k for k in d["clips"][0]["edit"]["keeps"] if k["why"] == "kept by you"]
                self.assertEqual(keeps(json.loads(post("/api/cuts/p/v", {"action": "label", "start": 1.3, "end": 4.4, "text": ""}).read())), [])
                named = json.loads(post("/api/cuts/p/v", {"action": "label", "start": 1.3, "end": 4.4, "text": "the hello"}).read())
                self.assertEqual(keeps(named), [{"start": 1.3, "end": 4.4, "why": "kept by you"}])  # naming a clip keeps it, once
                self.assertEqual(len(keeps(json.loads(post("/api/cuts/p/v", {"action": "label", "start": 1.3, "end": 4.4, "text": "the hello"}).read()))), 1)
                with self.assertRaises(urllib.error.HTTPError):
                    post("/api/cuts/p/v", {"action": "label", "start": 1.3, "end": 4.4, "text": "x" * 201})
                post("/api/cuts/p/v", {"action": "reset"})
                card = json.loads(get("/api/projects").read())[0]
                self.assertEqual((card["tiers"], card["stage"]), ({"keep": 0, "unmarked": 1, "cut": 1}, "processing"))  # edited, so it left the Inbox
                self.assertIn("the hello", card["search"])
                # three tiers: mark the unmarked footage keep by hand; completing can settle the rest as cut
                post("/api/cuts/p/v", {"action": "cut", "start": 3.0, "end": 3.2})  # splits "hello" in two
                left = json.loads(get("/api/project/p").read())["clips"][0]["unmarked"]
                self.assertEqual(len(left), 2)
                post("/api/cuts/p/v", {"action": "keep", "start": left[0][0], "end": left[0][1]})
                self.assertEqual(json.loads(get("/api/project/p").read())["clips"][0]["unmarked"], left[1:])
                done = lambda **kw: mock.patch.object(cli, "finalize", **kw)

                def complete(body):  # it runs in the background: wait for the corner to say how it went
                    post("/api/stage/p", {"stage": "completed", **body})
                    for _ in range(200):
                        job = json.loads(get("/api/saves").read())[-1]
                        if job["state"] in ("done", "failed"):
                            return job
                        time.sleep(.05)
                    self.fail("still saving")
                with done(return_value={"clips": 1}) as fin, mock.patch("nip.view.library_answers", return_value=True):
                    self.assertEqual(complete({"unmarked": "cut"})["saved"], {"clips": 1})
                fin.assert_called_once()
                with done(side_effect=FileNotFoundError(2, "No such file", "ffmpeg")), mock.patch("nip.view.library_answers", return_value=True):
                    job = complete({})
                self.assertEqual((job["state"], job["error"]), ("failed", "Footage Flow can't find ffmpeg."))
                self.assertEqual(json.loads(get("/api/project/p").read())["stage"], "processing")  # failed, so it stays there
                with mock.patch("nip.view.library_answers", return_value=False):
                    self.assertIn("isn’t answering", complete({})["error"])
                post("/api/saves/p", {})
                self.assertEqual(json.loads(get("/api/saves").read()), [])
                self.assertEqual(json.loads(get("/api/project/p").read())["clips"][0]["unmarked"], [])
                # stages: opened, then completed; any of it can be deleted, to the Trash
                post("/api/cuts/p/v", {"action": "uncut", "start": left[1][0]})
                self.assertEqual(json.loads(post("/api/stage/p", {"stage": "processing"}).read())["stage"], "processing")
                with done(return_value={}), mock.patch("nip.view.library_answers", return_value=True):
                    complete({"unmarked": "keep"})
                self.assertEqual(json.loads(get("/api/project/p").read())["clips"][0]["unmarked"], [])
                # the old stages: saved clips make it Completed, otherwise it still has that step to do
                info = cli.load(lib / "p" / "project.json")
                cli.save(lib / "p" / "project.json", {**info, "stage": "exported"})
                self.assertEqual(json.loads(get("/api/project/p").read())["stage"], "processing")
                cli.save(lib / "p" / "project.json", {**info, "stage": "processed", "finalized": {"clips": 1}})
                self.assertEqual(json.loads(get("/api/project/p").read())["stage"], "completed")
                # Completed shows only what was kept; trimming it stays in Completed, unsaved until the new clips replace the old
                d3 = json.loads(get("/api/project/p").read())["clips"][0]
                kept = d3["segments"]
                self.assertTrue(kept and not any(s["gap"] for s in kept))
                self.assertTrue(all(any(s["a"] <= (w["start"] + w["end"]) / 2 < s["b"] for s in kept) for w in d3["words"]))
                self.assertLess(len(d3["words"]), len(cli.load(lib / "p" / "v.nip.json")["words"]))
                for act in ("restore", "uncut", "unkeep", "merge", "reset"):
                    with self.assertRaises(urllib.error.HTTPError) as cm:
                        post("/api/cuts/p/v", {"action": act, "start": 0, "end": 1})
                    self.assertIn("Processing", json.loads(cm.exception.read())["error"])
                post("/api/notes/p/v", {"action": "add", "t": None, "text": "later"})
                self.assertNotIn("unsaved", cli.load(lib / "p" / "project.json"))  # a note changes no clip
                trimmed = json.loads(post("/api/cuts/p/v", {"action": "cut", "start": kept[0]["a"], "end": kept[0]["a"] + .3}).read())
                self.assertEqual((trimmed["stage"], trimmed["unsaved"]), ("completed", True))
                self.assertTrue(json.loads(get("/api/projects").read())[0]["unsaved"])
                with done(return_value={}) as fin, mock.patch("nip.view.library_answers", return_value=True):
                    complete({"unmarked": "keep"})
                fin.assert_called_once()
                self.assertEqual(json.loads(get("/api/project/p").read())["stage"], "completed")  # never left Completed
                with done(side_effect=ValueError("no")), mock.patch("nip.view.library_answers", return_value=True):
                    complete({"unmarked": "keep"})
                info = cli.load(lib / "p" / "project.json")
                self.assertEqual((cli.stage_of(info), "finalized" in info, "unsaved" in info), ("processing", False, False))  # the panel says it's back there
                with self.assertRaises(urllib.error.HTTPError):
                    post("/api/stage/p", {"stage": "done"})
                self.assertEqual(json.loads(post("/api/stage/p", {"stage": "inbox"}).read())["stage"], "inbox")  # any stage, back too
                media = json.loads(get("/api/projects").read())[0]["media"]  # the card scrubs these
                self.assertEqual((media[0][:2], round(sum(m[2] for m in media), 2)), (["v.mov", 0], 4.4))
                cli.save(lib / "p" / "project.json", {**cli.load(lib / "p" / "project.json"), "my_description": "Pockets"})
                self.assertTrue(json.loads(get("/api/projects").read())[0]["named"])  # bundling onto it keeps this name, no prompt
                with mock.patch.multiple(cli, TRASH=Path(d) / "trash", FINAL=Path(d) / "final"):
                    (Path(d) / "trash").mkdir()
                    post("/api/clear/p", {})
                    self.assertTrue((Path(d) / "trash" / "p" / "raw" / "v.mov").exists())
                self.assertFalse((lib / "p").exists())
                server.shutdown()


class SelfUpdate(unittest.TestCase):
    def test_pulls_new_code_but_never_over_changes_here(self):
        import nip.view as view
        git = lambda d, *a: subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            git(d, "init", "-q", "-b", "main", "origin")
            (d / "origin" / "a.txt").write_text("1")
            git(d / "origin", "add", "a.txt")
            git(d / "origin", "commit", "-qm", "one")
            git(d, "clone", "-q", "origin", "here")
            with mock.patch.object(view, "REPO", d / "here"):
                self.assertFalse(view.update())  # nothing new
                (d / "origin" / "a.txt").write_text("2")
                git(d / "origin", "commit", "-qam", "two")
                self.assertTrue(view.update())
                self.assertEqual((d / "here" / "a.txt").read_text(), "2")
                (d / "origin" / "a.txt").write_text("3")
                git(d / "origin", "commit", "-qam", "three")
                (d / "here" / "a.txt").write_text("mine")
                with self.assertRaises(ValueError):
                    view.update()
                self.assertEqual((d / "here" / "a.txt").read_text(), "mine")
            with mock.patch.object(view, "REPO", d):
                with self.assertRaises(ValueError):  # not a checkout
                    view.update()


class Unbundle(unittest.TestCase):
    def test_take_a_video_out_of_a_bundle(self):
        import nip.cli as cli
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cli, "LIBRARY", Path(d)):
            proj = Path(d) / "2026-12-13_demo"
            (proj / "raw").mkdir(parents=True)
            for stem in ("a", "b"):
                (proj / "raw" / f"{stem}.mov").write_bytes(b"v")
                cli.save(proj / f"{stem}.nip.json", {"source": f"{stem}.mov", "edit": {"description": "beach day" if stem == "b" else None, "tags": ["beach"]}})
            cli.save(proj / "project.json", {"description": "demo", "tags": [], "clips": ["a", "b"], "stage": "processing",
                                             "stories": [{"id": 1, "pieces": [{"stem": "a", "start": 0, "end": 1}]}]})
            with self.assertRaises(ValueError):
                cli.unbundle(proj, "a")  # an edit uses it
            out = cli.unbundle(proj, "b")
            self.assertEqual(out.name, "2026-12-13_beach-day")
            self.assertEqual(cli.load(out / "project.json"), {"description": "beach day", "tags": ["beach"], "clips": ["b"], "stories": [], "stage": "processing"})
            self.assertEqual(([f.name for f in (out / "raw").iterdir()], cli.load(proj / "project.json")["clips"]), (["b.mov"], ["a"]))
            self.assertFalse((proj / "b.nip.json").exists())
            for stem in ("a", "nope"):
                with self.assertRaises(ValueError):  # the last video, or one not in it
                    cli.unbundle(proj, stem)


class Export(unittest.TestCase):
    def test_ingest_and_export_end_to_end(self):
        import nip.cli as cli
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            with mock.patch.multiple(cli, INBOX=d / "inbox", LIBRARY=d / "lib", STAGING=d / "stage", EXPORTS=d / "out", UNREADABLE=d / "bad"):
                for p in (cli.INBOX, cli.LIBRARY, cli.EXPORTS):
                    p.mkdir()
                for name in ("a", "b"):
                    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=15:s=1440x2560:r=30",
                                    "-f", "lavfi", "-i", "sine=d=15", "-shortest", str(cli.INBOX / f"{name}.mp4")],
                                   check=True)
                (cli.INBOX / "airdrop.mov").write_bytes(b"bplist00")  # a placeholder, not a video: set aside, not blocking
                words, _ = script("NIP this is demo day / Take one / bad / Take two / good")
                with mock.patch.object(cli, "transcribe", return_value=(words, [])), \
                        mock.patch.object(cli, "settled", return_value=True):
                    cli.ingest()
                projs = sorted(cli.LIBRARY.iterdir())  # each loose video is its own project
                self.assertEqual([p.name for p in (d / "bad").iterdir()], ["airdrop.mov"])
                self.assertEqual([p.name[11:] for p in projs], ["a_demo-day", "b_demo-day"])
                with self.assertRaises(ValueError):
                    cli.bundle(projs[:1], "Demo day")
                for p, when in zip(projs, ("2026-11-02T10:00:00Z", "2026-11-02T09:00:00Z")):  # b was filmed first
                    clip = cli.load(next(p.glob("*.nip.json")))
                    cli.save(next(p.glob("*.nip.json")), {**clip, "created": when})
                proj = cli.bundle(projs, "Demo day")
                self.assertEqual([p.name for p in cli.LIBRARY.iterdir()], [proj.name])  # the old folders are gone
                self.assertTrue(proj.name.endswith("_demo-day"))
                info = json.loads((proj / "project.json").read_text())
                self.assertEqual((info["clips"], info["my_description"], info["stage"]), (["b", "a"], "Demo day", "inbox"))
                # finalize: nothing unmarked allowed; then one lossless file and one info file per kept clip
                with mock.patch.multiple(cli, FINAL=d / "final", HANDOFFS=d / "handoffs", TRASH=d / "bin", INDEX=d / "index.json", HOME=d):
                    with self.assertRaises(ValueError):
                        cli.finalize(proj)
                    for stem in ("a", "b"):
                        f = proj / f"{stem}.nip.json"
                        c = cli.load(f)
                        for x, y in unmarked(cli.decisions(c)):
                            cli.add_cut(c, x, y, "my_keeps")
                        cli.set_label(c, 9.4, 15.0, "the good/bit" if stem == "a" else "")
                        cli.save(f, c)
                    r = cli.finalize(proj)
                    folder = f"Demo day ({proj.name[:10]})"
                    got = sorted(f.name for f in (d / "final" / "Unused" / folder).iterdir())
                    self.assertEqual((r["clips"], got), (2, ["01 b.mp4", "02 the goodbit.mp4", "_info"]))  # editors just see the clips
                    info = d / "final" / "Unused" / folder / "_info"
                    self.assertEqual(sorted(f.name for f in info.iterdir() if "goodbit" in f.name),
                                     ["02 the goodbit.jpg", "02 the goodbit.json", "02 the goodbit.preview.mp4"])
                    self.assertFalse((d / ".finalizing" / proj.name).exists())
                    side = cli.load(info / "02 the goodbit.json")
                    self.assertEqual((side["name"], side["source"], side["bundle"]), ("the good/bit", "a.mp4", "Demo day"))
                    self.assertEqual(side["words"][0]["start"], round(words[-1]["start"] - side["source_start"], 2))  # times from the clip's start
                    self.assertGreater(cli.probe(d / "final" / "Unused" / folder / "02 the goodbit.mp4")[0], 5)
                    self.assertTrue((proj / "raw" / "a.mp4").exists())  # the original stays
                    self.assertEqual((cli.load(proj / "project.json")["finalized"]["clips"], cli.load(proj / "project.json")["stage"]), (2, "completed"))
                    cli.save(info / "02 the goodbit.json", {**cli.load(info / "02 the goodbit.json"), "tags": ["curve throw"]})
                    cli.finalize(proj)  # redoing it replaces the result; the old one goes to the Trash
                    self.assertEqual(cli.load(info / "02 the goodbit.json")["tags"], ["curve throw"])  # tags outlive it
                    # trimmed after completing: the shorter clip replaces the old one, and undo can't reach back past it
                    long = cli.probe(d / "final" / "Unused" / folder / "02 the goodbit.mp4")[0]
                    c = cli.load(proj / "a.nip.json")
                    cli.remember(c)
                    cli.add_cut(c, side["source_start"], side["source_start"] + 2)
                    cli.save(proj / "a.nip.json", c)
                    cli.finalize(proj, sort={"mode": "action", "tags": ["throwing"]})
                    info = d / "final" / "Unused" / folder / "_info"
                    self.assertEqual({cli.load(f)["reusable"] for f in info.glob("*.json")}, {True})
                    cli.finalize(proj)  # an update keeps the sorting
                    self.assertEqual([(m["reusable"], "throwing" in m["tags"]) for m in map(cli.load, info.glob("*.json"))], [(True, True)] * 2)
                    spoke = cli.load(proj / "a.nip.json")  # what's said while filming is that video's alone
                    cli.save(proj / "a.nip.json", {**spoke, "edit": {**spoke["edit"], "reusable": False, "video_tags": ["talking head"]}})
                    cli.finalize(proj, sort={"mode": "action", "tags": []})
                    labels = {m["source"]: m for m in map(cli.load, info.glob("*.json"))}
                    self.assertEqual((labels["a.mp4"]["spoken"], labels["b.mp4"]["spoken"], "talking head" in labels["a.mp4"]["tags"], "talking head" in labels["b.mp4"]["tags"]), (True, False, True, False))
                    cli.save(proj / "a.nip.json", spoke)
                    for f in info.glob("*.json"):
                        m = cli.load(f)
                        cli.save(f, {**m, "spoken": False, "tags": [t for t in m["tags"] if t != "talking head"]})
                    self.assertLess(cli.probe(d / "final" / "Unused" / folder / "02 the goodbit.mp4")[0], long - 1)
                    self.assertEqual(sorted(f.name for f in (d / "final" / "Unused" / folder).iterdir()), got)
                    self.assertEqual(cli.load(proj / "a.nip.json").get("undo"), None)
                    # the Library: listed, served, tagged, and only from inside the finalized folder
                    import threading
                    import urllib.error
                    import urllib.parse
                    import urllib.request
                    import nip.view as view
                    server = view.ThreadingHTTPServer(("127.0.0.1", 0), view.Handler)
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                    base = f"http://127.0.0.1:{server.server_port}"
                    get = lambda u: urllib.request.urlopen(base + u)
                    listed = json.loads(get("/api/clips").read())
                    self.assertEqual([(c["name"], c["file"]) for c in listed], [("", "01 b.mp4"), ("the good/bit", "02 the goodbit.mp4")])
                    self.assertNotIn("words", listed[0])
                    q = urllib.parse.quote
                    self.assertGreater(len(get(f"/final/{q(folder)}/{q('02 the goodbit.jpg')}").read()), 500)
                    self.assertGreater(len(get(f"/final/{q(folder)}/{q('02 the goodbit.preview.mp4')}").read()), 500)
                    post = lambda u, b: urllib.request.urlopen(urllib.request.Request(base + u, data=json.dumps(b).encode()))
                    self.assertEqual(json.loads(post(f"/api/clip/{q(folder)}/{q('02 the goodbit')}", {"tags": [" Curve ", ""]}).read())["tags"], ["curve"])
                    self.assertTrue(cli.load(info / "02 the goodbit.json")["reusable"])  # tags alone leave it
                    post(f"/api/clip/{q(folder)}/{q('02 the goodbit')}", {"tags": ["curve"], "reusable": False})
                    self.assertIs(cli.load(info / "02 the goodbit.json")["reusable"], False)
                    # picked clips: copied in the order picked, into a new folder, never over an old one
                    picks = {"name": "My/ video", "clips": [{"folder": folder, "file": "02 the goodbit.mp4"}, {"folder": folder, "file": "01 b.mp4"}]}
                    self.assertEqual(json.loads(post("/api/handoff", picks).read())["folder"], "My video")
                    self.assertEqual(json.loads(post("/api/handoff", picks).read())["folder"], "My video 2")
                    self.assertEqual(sorted(f.name for f in (d / "handoffs" / "My video").iterdir()), ["01 the goodbit.mp4", "02 b.mp4"])
                    self.assertEqual(sorted(f.name for f in (d / "handoffs").iterdir()), ["My video", "My video 2"])
                    for bad in ({"name": "x", "clips": []}, {"name": "/", "clips": picks["clips"]}, {"name": "x", "clips": "y"},
                                {"name": "x", "clips": [{"folder": folder, "file": "nope.mp4"}]}):
                        with self.assertRaises(urllib.error.HTTPError):
                            post("/api/handoff", bad)
                    # used: the folder moves, by the app or by hand, and clips still load from it
                    post(f"/api/used/{proj.name}", {"used": True})
                    self.assertTrue((d / "final" / "Used" / folder).is_dir())
                    self.assertTrue(all(c["used"] for c in json.loads(get("/api/clips").read())))
                    self.assertGreater(len(get(f"/final/{q(folder)}/{q('02 the goodbit.jpg')}").read()), 500)
                    (d / "final" / "Used" / folder).rename(d / "final" / "Unused" / folder)
                    self.assertFalse(any(c["used"] for c in json.loads(get("/api/clips").read())))
                    post(f"/api/used/{proj.name}", {"used": True})
                    with mock.patch.object(cli, "FINAL", d / "unplugged"):  # the library out of reach: search still works
                        self.assertEqual(len(json.loads(get("/api/clips").read())), 2)
                    for bad in (lambda: get(f"/final/{q(folder)}/..%2Fnope.mp4"), lambda: post("/api/clip/x/y", {"tags": []}),
                                lambda: post(f"/api/clip/{q(folder)}/{q('01 b')}", {"tags": "x"})):
                        with self.assertRaises(urllib.error.HTTPError):
                            bad()
                    server.shutdown()
                    self.assertEqual(sorted(f.name for f in (d / "bin").iterdir()), [folder, f"{folder} 2", f"{folder} 3", f"{folder} 4"])
                    # renamed, it moves to a folder of the new name with its tags; another bundle's folder is never taken
                    (d / "final" / "Unused" / "Reel (2026-01-01)").mkdir()
                    with mock.patch.object(cli, "library_folder", return_value="Reel (2026-01-01) 2"):
                        cli.finalize(proj)
                    self.assertFalse((d / "final" / "Used" / folder).exists())  # completing it again stays on its shelf
                    self.assertEqual(cli.load(d / "final" / "Used" / "Reel (2026-01-01) 2" / "_info" / "02 the goodbit.json")["tags"], ["curve"])
                    self.assertEqual(cli.library_folder(Path("2026-01-01_x"), {"my_description": "Reel."}), "Reel (2026-01-01) 3")
                    self.assertEqual(cli.library_folder(Path("2026-01-01_x"), {"my_description": "Reel", "library_folder": "Reel (2026-01-01)"}), "Reel (2026-01-01)")
                    self.assertEqual(cli.library_folder(Path("2026-01-02_x"), {"description": None}), "2026-01-02_x")
                    self.assertFalse(list((d / "final").glob(".*")))
                self.assertFalse(any(cli.INBOX.iterdir()))
                story = {"title": "Best bits", "pieces": [{"stem": "b", "start": 1.0, "end": 2.0},
                                                          {"stem": "a", "start": 3.0, "end": 4.5}]}
                final = cli.export_story(proj, story)
                dur, _ = cli.probe(final)
                self.assertAlmostEqual(dur, 2.5, delta=0.2)  # two videos joined in Claude's order
                size = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                       "stream=width,height", "-of", "csv=p=0", str(final)],
                                      capture_output=True, text=True, check=True).stdout.strip()
                self.assertEqual(size, "1080,1920")  # portrait source scaled to the social size
                self.assertEqual(sorted(f.name for f in (cli.EXPORTS / proj.name).glob(".*")), [])
                if Path(cli.FINISHER).exists():  # a cover: a frame from inside the edit, its title drawn on, full size
                    with mock.patch.multiple(cli, HOME=d, LOOK=d / "look.json"):
                        pick = cli.pick_cover(proj, story)
                        self.assertTrue(any(p["stem"] == pick["stem"] and p["start"] <= pick["at"] <= p["end"] for p in story["pieces"]), pick)
                        cover = cli.cover_image(proj, pick["stem"], pick["at"], "Demo day wins", d / "c.jpg")
                        size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(cover)],
                                              capture_output=True, text=True, check=True).stdout.strip()
                        self.assertEqual(size, "1080,1920")
                        self.assertEqual([f.name for f in d.glob("*.ass")], [])  # its subtitle file is cleaned up


class Robustness(unittest.TestCase):
    def test_filming_source_comes_from_the_file(self):
        for model, tags in (("iPhone 12 Pro", ["iphone"]), ("Ray-Ban Meta Smart Glasses 2", ["meta glasses"]), ("Oakley Meta HSTN", ["meta glasses"]), ("Pixel 9", []), (None, [])):
            fmt = {"tags": {"com.apple.quicktime.model": model} if model else {}}
            with mock.patch.object(cli, "file_format", return_value=fmt):
                self.assertEqual(cli.camera("v.mov"), tags, model)

    def test_completing_sorts_a_bundles_clips(self):
        from nip import brief
        import nip.view as view
        with tempfile.TemporaryDirectory() as d:
            infos = Path(d)
            def bundle():
                for n, name, words in ((1, "Intro", ["hi", "there"]), (2, "Throw", [])):
                    cli.save(infos / f"0{n}.json", {"name": name, "tags": ["mine"], "duration": 2, "words": [{"w": w} for w in words]})
            got = lambda: [(c["reusable"], c["tags"]) for c in map(cli.load, sorted(infos.glob("*.json")))]
            bundle()
            with mock.patch.object(brief, "claude_json", side_effect=AssertionError("no Claude needed")):
                cli.sort_clips(infos, {"mode": "talking", "tags": []})
                self.assertEqual(got(), [(False, ["mine", "talking head"])] * 2)
                bundle()
                cli.sort_clips(infos, {"mode": "action", "tags": ["throwing", "mine"]})
                self.assertEqual(got(), [(True, ["mine", "throwing"])] * 2)
            bundle()
            answer = {"clips": [{"clip": 2, "reusable": True, "tags": [" Throwing ", ""]}, {"clip": 1, "reusable": False, "tags": ["talking head"]}]}
            with mock.patch.object(brief, "claude_json", return_value=answer) as ask:
                cli.sort_clips(infos, {"mode": "custom", "tags": [], "text": "keep the throws"})
            self.assertIn("keep the throws", ask.call_args[0][0])
            self.assertIn('[1] name="Intro" 2.0s, 1.0 words per second, said="hi there"', ask.call_args[0][0])
            self.assertEqual(got(), [(False, ["mine", "talking head"]), (True, ["mine", "throwing"])])  # by number, not by order
            bundle()
            with mock.patch.object(brief, "claude_json", return_value={"clips": answer["clips"][:1]}):
                with self.assertRaises(RuntimeError):
                    cli.sort_clips(infos, {"mode": "mixed", "tags": []})
            self.assertNotIn("reusable", cli.load(infos / "01.json"))  # all or nothing
            bundle()
            cli.save(infos / "02.json", {**cli.load(infos / "02.json"), "reusable": True, "spoken": True})
            cli.sort_clips(infos, {"mode": "talking", "tags": []})
            self.assertEqual(got(), [(False, ["mine", "talking head"]), (True, ["mine"])])  # what was said while filming stands
        self.assertIsNone(view.clean_sort(None))
        self.assertEqual(view.clean_sort({"mode": "action", "tags": [" Gameplay ", ""]})["tags"], ["gameplay"])
        for bad in ("mixed", {"mode": "x"}, {"mode": "custom"}, {"mode": "custom", "text": "  "}, {"mode": "action", "tags": "y"}):
            with self.assertRaises(ValueError):
                view.clean_sort(bad)

    def test_on_screen_captions_follow_the_edit(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            with mock.patch.multiple(cli, VOCABULARY=d / "v.txt"):
                (d / "v.txt").write_text("linear ball = Linderball\n")
                w = lambda text, a: {"w": text, "start": a, "end": a + .3}
                cli.save(d / "a.nip.json", {"words": [w("skip", 1.0), w("throw", 5.0), w("the", 5.4), w("linear", 5.8), w("ball.", 6.1), w("Next", 6.6)]})
                story = {"pieces": [{"stem": "a", "start": 4.9, "end": 6.5}, {"stem": "a", "start": .9, "end": 1.4}]}
                got = cli.story_words(d, story)
            self.assertEqual([(x["w"], x["start"]) for x in got], [("throw", .1), ("the", .5), ("Linderball.", .9), ("skip", 1.7)])  # moved into the edit's time, spelled your way
            look = {**cli.LOOK_START, "words_at_once": 2, "highlight": "#112233", "pop": False}
            ass = cli.caption_ass(got, look, "Watch {this}", 3.0)
            events = [l for l in ass.splitlines() if l.startswith("Dialogue")]
            self.assertIn("Hook,,0,0,0,,Watch (this)", events[0])  # braces would be read as styling
            words = [e.split(",,0,0,0,,")[1] for e in events[1:]]
            self.assertEqual(words[0], "{\\c&H00332211&}throw{\\c&H00FFFFFF&} the")  # the word being said, highlighted; ASS colors run blue, green, red
            self.assertEqual(len(words), 4)
            self.assertNotIn("skip", words[2])  # a sentence's end starts a new line
            self.assertEqual(cli.caption_ass([], look, "", 3).count("Dialogue"), 0)
            loud = cli.caption_ass(got[:1], {**look, "uppercase": True, "pop": True}, "", 3)
            self.assertIn("THROW", loud)
            self.assertIn("\\fscx115", loud)  # the word being said pops

    @unittest.skipUnless(Path(cli.FINISHER).exists(), "needs ffmpeg-full")
    def test_finishing_draws_captions_and_mixes_music(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            with mock.patch.multiple(cli, HOME=d, BRAND=d / "Brand", LOOK=d / "Brand" / "look.json"):
                run = lambda *a: subprocess.run(["ffmpeg", "-v", "error", "-y", *a], check=True)
                run("-f", "lavfi", "-i", "testsrc=d=4:s=270x480", "-f", "lavfi", "-i", "sine=f=300:d=4", "-shortest", str(d / "v.mp4"))
                run("-f", "lavfi", "-i", "sine=f=500:d=1.5", str(d / "m.m4a"))  # shorter than the video: it loops
                out = cli.finish(d / "v.mp4", [{"w": "hello", "start": .2, "end": .8}], d / "out.mp4", "A hook", d / "m.m4a")
                self.assertAlmostEqual(cli.probe(out)[0], 4, delta=.3)
                self.assertTrue(cli.LOOK.exists())  # the look file, made with defaults to change
                meter = subprocess.run([cli.FINISHER, "-hide_banner", "-i", str(out), "-af", "ebur128", "-f", "null", "-"], capture_output=True, text=True).stderr
                self.assertAlmostEqual(float(re.findall(r"I:\s+(-?[\d.]+) LUFS", meter)[-1]), -14, delta=1.5)  # where the platforms play things

    def test_posting_through_zernio(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from nip import post
        seen, stored = [], {}

        class Zernio(BaseHTTPRequestHandler):  # a stand-in that answers the way Zernio's docs say it does
            def log_message(self, *a): pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                seen.append(("GET", self.path, self.headers.get("Authorization"), None, None))
                if self.path.startswith("/accounts"):
                    return self.reply(200, {"accounts": [{"_id": "tt1", "platform": "tiktok"}, {"_id": "ig1", "platform": "instagram"},
                                                         {"_id": "yt1", "platform": "youtube"}, {"_id": "li1", "platform": "linkedin"}]})
                self.reply(200, {"post": {"_id": "p1", "platforms": [{"platform": "tiktok", "status": "published", "platformPostUrl": "https://tiktok.com/v/1"},
                                                                    {"platform": "instagram", "status": "published", "platformPostUrl": "https://instagram.com/r/1"}]}})

            def do_PUT(self):
                stored[self.path] = (self.headers.get("Content-Type"), self.headers.get("Authorization"), self.rfile.read(int(self.headers["Content-Length"])))
                self.reply(200, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append(("POST", self.path, self.headers.get("Authorization"), self.headers.get("Idempotency-Key"), body))
                if self.path == "/media/presign":
                    return self.reply(200, {"uploadUrl": f"{base}/put/{body['filename']}", "publicUrl": f"https://cdn/{body['filename']}"})
                if body["platforms"][0]["platform"] == "youtube":
                    return self.reply(400, {"error": "title too long", "code": "invalid_field_value"})
                self.reply(201, {"post": {"_id": "p1", "status": "publishing", "platforms": [{"platform": "tiktok", "status": "publishing"},
                                                                                             {"platform": "instagram", "status": "published", "platformPostUrl": "https://instagram.com/r/1"}]}})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Zernio)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            with mock.patch.multiple(cli, HOME=d, VIDEOS=d / "Videos", DRAFTS=d / "Drafts", FINAL=d / "Library"), mock.patch.multiple(post, API=base, KEY=d / "key.txt"), \
                    mock.patch.dict(os.environ, {"ZERNIO_API_KEY": ""}):
                self.assertEqual(post.setup(), {"connected": False, "accounts": []})
                v = d / "Videos" / "Unposted" / "Toss"  # spaces in the file name below: they can't go in an upload address
                v.mkdir(parents=True)
                (v / "Big Toss.mov").write_bytes(b"video")
                (v / "Big Toss-Cover.jpg").write_bytes(b"cover")
                cli.update_video(v, title="Toss " * 30, captions={"instagram": "Insta words", "tiktok": "TikTok words"}, reviewed=True)
                post.KEY.write_text("sk_test\n")
                self.assertEqual(post.setup()["accounts"], ["instagram", "tiktok", "youtube"])
                got = post.publish("Unposted/Toss", "2026-11-18T09:00:00", "America/Denver")
                self.assertEqual(stored["/put/Big-Toss.mov"], ("video/quicktime", None, b"video"))  # straight to storage, without the key
                self.assertIn("/put/Big-Toss-Cover.jpg", stored)
                posts = [s for s in seen if s[0] == "POST" and s[1] == "/posts"]
                main, yt = posts[0][4], posts[1][4]
                self.assertEqual([e["platform"] for e in main["platforms"]], ["tiktok", "instagram"])
                self.assertEqual({e["platform"]: e["customContent"] for e in main["platforms"]}, {"tiktok": "TikTok words", "instagram": "Insta words"})
                self.assertEqual(main["platforms"][1]["platformSpecificData"], {"instagramThumbnail": "https://cdn/Big-Toss-Cover.jpg"})
                self.assertTrue(main["tiktokSettings"]["content_preview_confirmed"] and main["tiktokSettings"]["express_consent_given"])
                self.assertEqual(main["tiktokSettings"]["video_cover_image_url"], "https://cdn/Big-Toss-Cover.jpg")
                self.assertEqual((main["scheduledFor"], main["timezone"]), ("2026-11-18T09:00:00", "America/Denver"))
                self.assertEqual(len(yt["platforms"][0]["platformSpecificData"]["title"]), 100)  # YouTube's limit
                self.assertTrue(all(s[2] == "Bearer sk_test" for s in seen if s[1] != "/put"))
                self.assertNotEqual(posts[0][3], posts[1][3])
                self.assertEqual((got["posts"]["youtube"]["status"], got["posts"]["youtube"]["error"]), ("failed", "Zernio said: title too long"))  # YouTube failing...
                self.assertEqual(got["posts"]["instagram"]["url"], "https://instagram.com/r/1")  # ...doesn't stop the other two
                self.assertEqual(got["id"], "Posted/Toss")  # live somewhere, so it moved
                self.assertEqual(cli.video_info(cli.video_path(got["id"]))["posts"]["tiktok"]["url"], "https://tiktok.com/v/1")  # caught up from Zernio
                post.publish("Posted/Toss", "2026-11-18T09:00:00", "America/Denver", ["tiktok", "instagram"])  # pressing Post again
                self.assertEqual([s[3] for s in seen if s[:2] == ("POST", "/posts")][-1], posts[0][3])  # same key, so Zernio won't post twice
                with mock.patch.object(post, "call", return_value=(200, {"platformAnalytics": [
                        {"platform": "tiktok", "analytics": {"views": 6696, "likes": 118, "completionRate": 0.16, "retentionCurve": [1, .5], "impressions": 0}},
                        {"platform": "linkedin", "analytics": {"views": 1}}]})) as asked:
                    st = post.stats("Posted/Toss")
                    self.assertEqual(st["tiktok"], {"views": 6696, "likes": 118, "completionRate": 0.16})  # the numbers worth seeing, nothing else
                    self.assertEqual(post.stats("Posted/Toss")["tiktok"]["views"], 6696)
                    self.assertEqual(asked.call_count, 1)  # under an hour old: kept, not asked again
                    self.assertEqual(post.stats_due(), [])
                self.assertEqual(post.results({"status": "scheduled", "scheduledFor": "2026-11-19T00:00:00.000Z", "platforms": [{"platform": "tiktok", "status": "pending"}]}),
                                 {"tiktok": {"status": "scheduled", "url": "", "error": "", "when": "2026-11-19T00:00:00.000Z"}})  # Zernio's "pending" on a scheduled post means scheduled
                calls = []
                fake = lambda method, path, body=None, idem=None: (calls.append((method, path, body)), (200, {"post": {"status": "scheduled", "scheduledFor": "2026-11-20T16:00:00.000Z", "platforms": [{"platform": "tiktok", "status": "pending"}]}}))[1]
                cli.update_video(cli.video_path("Posted/Toss"), posts={"tiktok": {"status": "scheduled", "post": "s1", "when": "x"}, "instagram": {"status": "published", "post": "p0", "url": "u"}})
                with mock.patch.object(post, "call", fake):
                    moved = post.reschedule("Posted/Toss", "2026-11-20T09:00:00", "America/Denver")
                    self.assertEqual((calls[-1], moved["tiktok"]["when"]), (("PUT", "/posts/s1", {"scheduledFor": "2026-11-20T09:00:00", "timezone": "America/Denver"}), "2026-11-20T16:00:00.000Z"))
                    self.assertEqual(post.cancel("Posted/Toss"), ["tiktok"])
                    self.assertEqual(calls[-1][:2], ("DELETE", "/posts/s1"))  # only what's scheduled: the live Instagram post is left alone
                    self.assertEqual(list(cli.video_info(cli.video_path("Posted/Toss"))["posts"]), ["instagram"])
                    with self.assertRaisesRegex(ValueError, "Nothing is scheduled"):
                        post.reschedule("Posted/Toss", "2026-11-20T09:00:00", "America/Denver")
                cli.update_video(cli.video_path("Posted/Toss"), reviewed=False)
                with self.assertRaisesRegex(ValueError, "save its captions"):
                    post.publish("Posted/Toss")
                post.KEY.write_text("not a key")
                with self.assertRaisesRegex(ValueError, "API key"):
                    post.call("GET", "/accounts")

    def test_inbox_finds_what_needs_a_reply_and_learns_how_you_reply(self):
        from nip import brief, post
        sent = []
        owner, fan = {"isOwner": True, "username": "linderball"}, {"isOwner": False, "username": "fan1"}

        def zernio(method, path, body=None, idem=None):
            if method == "POST":
                sent.append((path, body, idem))
                return 200, {"success": True}
            if path.startswith("/accounts"):
                return 200, {"accounts": [{"_id": "ig", "platform": "instagram", "profileId": {"_id": "p1", "name": "Linderball"}}, {"_id": "tt", "platform": "tiktok", "profileId": "p1"}]}  # both forms seen
            if path.startswith("/inbox/comments?"):
                return 200, {"data": [{"id": "post1", "platform": "instagram", "accountId": "ig", "commentCount": 3, "content": "Print farm", "permalink": "u"},
                                      {"id": "post2", "platform": "tiktok", "accountId": "tt", "commentCount": 0}]}
            if path.startswith("/inbox/comments/post1"):
                return 200, {"comments": [
                    {"id": "c1", "message": "Where can I buy one?", "from": fan, "createdTime": "2026-11-17T10:00:00Z", "canReply": True, "canHide": True, "canLike": True, "replies": []},
                    {"id": "c2", "message": "So cool", "from": fan, "createdTime": "2026-11-17T09:00:00Z", "canReply": True, "replies": [{"message": "thanks!! 🙌", "from": owner}]},
                    {"id": "c3", "message": "my own note", "from": owner, "createdTime": "2026-11-17T08:00:00Z", "replies": []}]}
            if path.startswith("/inbox/conversations?accountId=ig"):
                return 200, {"data": [{"id": "dm1", "participantUsername": "buyer", "updatedTime": "2999-01-01T00:00:00Z"},
                                      {"id": "dm2", "participantUsername": "old", "updatedTime": "2999-01-01T00:00:00Z"},
                                      {"id": "dm3", "participantUsername": "ancient", "updatedTime": "2020-01-01T00:00:00Z"}]}  # too old to answer: not even looked at
            if path.startswith("/inbox/conversations?"):
                return 200, {"data": []}
            if path.startswith("/inbox/conversations/dm3/"):
                raise AssertionError("a conversation too old to answer was fetched")
            if path.startswith("/inbox/conversations/dm1/"):
                return 200, {"messages": [{"id": "m3", "direction": "incoming", "message": "Do you ship to Canada?", "createdAt": "2026-11-17T11:00:00Z"},
                                          {"id": "m2", "direction": "outgoing", "message": "yep, link in bio!"},
                                          {"id": "m1", "direction": "incoming", "message": "how much?"}]}
            return 200, {"messages": [{"id": "m9", "direction": "outgoing", "message": "you're welcome"}]}  # dm2: last word was yours

        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            with mock.patch.multiple(post, call=zernio, DONE_FILE=d / "done.json", EXAMPLES=d / "ex.json", REPLY_EDITS=d / "edits.json", CACHE={"at": 0, "items": None}), \
                    mock.patch.multiple(cli, DATA=d, STYLE=d / "style.md"):
                items = post.inbox()
                self.assertEqual([(i["key"], i["who"]) for i in items], [("dm:m3", "buyer"), ("comment:c1", "fan1")])  # newest first; answered, yours and finished threads left out
                self.assertEqual(items[0]["thread"][-1], {"from": "them", "text": "Do you ship to Canada?"})
                learned = cli.load(post.EXAMPLES)
                self.assertIn({"kind": "comment", "platform": "instagram", "them": "So cool", "you": "thanks!! 🙌"}, learned)  # your real replies
                self.assertIn({"kind": "dm", "platform": "instagram", "them": "how much?", "you": "yep, link in bio!"}, learned)
                answer = {"replies": [{"n": 2, "reply": "Link in bio!", "positive": False}, {"n": 1, "reply": "We sure do!", "positive": True}]}
                with mock.patch.object(brief, "claude_json", return_value=answer) as ask:
                    self.assertEqual(brief.reply_drafts(items), [{"reply": "We sure do!", "positive": True}, {"reply": "Link in bio!", "positive": False}])  # by number, in order
                self.assertIn('he replied "thanks!! 🙌"', ask.call_args[0][0])
                with mock.patch.object(brief, "claude_json", return_value={"replies": answer["replies"][:1]}), self.assertRaises(RuntimeError):
                    brief.reply_drafts(items)
                self.assertEqual(post.like_positive(["comment:c1", "dm:m3"]), {"comment:c1": "liked"})  # DMs can't be liked
                self.assertEqual(sent[-1][:2], ("/inbox/comments/post1/c1/like", {"accountId": "ig"}))
                self.assertEqual(post.like_positive(["comment:c1"]), {})  # already liked: not asked again
                post.reply("comment:c1", " Link in bio, ships worldwide! ", "Link in bio!")
                self.assertEqual(sent[-1][:2], ("/inbox/comments/post1", {"accountId": "ig", "commentId": "c1", "message": "Link in bio, ships worldwide!"}))
                self.assertEqual(cli.load(post.REPLY_EDITS), [{"them": "Where can I buy one?", "drafted": "Link in bio!", "sent": "Link in bio, ships worldwide!"}])
                post.reply("dm:m3", "We sure do!", "We sure do!")
                self.assertEqual(sent[-1][:2], ("/inbox/conversations/dm1/messages", {"accountId": "ig", "message": "We sure do!"}))
                self.assertEqual(len(cli.load(post.REPLY_EDITS)), 1)  # sent as drafted: nothing to learn
                with self.assertRaisesRegex(ValueError, "no longer waiting"):
                    post.reply("comment:c1", "again")
                self.assertEqual(post.said({"message": "", "attachments": [{"type": "image"}]}), "(sent image)")  # a photo, not an empty message
                self.assertEqual(post.said({"message": "", "isStoryMention": True}), "(mentioned you in their story)")
                post.dismiss("comment:c9")
                self.assertIn("comment:c9", post.done_ids())

    def test_finished_videos_from_draft_to_posted(self):
        from nip import brief
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            with mock.patch.multiple(cli, HOME=d, FINAL=d / "drive" / "Library", VIDEOS=d / "drive" / "Videos", DRAFTS=d / "drive" / "Videos" / "Drafts", STYLE=d / "drive" / "Style.md", CAPTION_EDITS=d / "drive" / "Edits.json"):
                (d / "drive").mkdir()
                cli.STYLE.write_text("Sound like us.")
                cut = d / "capcut.mp4"
                cut.write_bytes(b"video")
                (d / "capcut-Cover.jpg").write_bytes(b"jpg")  # CapCut's cover beside its export
                draft = cli.new_draft("Big/ toss", cut)
                self.assertEqual(cli.video_cover(draft).name, "Big toss-Cover.jpg")
                self.assertTrue(cut.exists())  # the user's export stays where it was
                answer = {"instagram": "Toss it! #linderball", "tiktok": "linderball toss #linderball"}
                with mock.patch.object(cli, "transcribe", return_value=([{"w": "toss"}], [])) as heard, mock.patch.object(brief, "claude_json", return_value=answer) as ask:
                    vid = cli.caption_video(draft)["id"]
                    cli.caption_video(draft, "shorter")
                heard.assert_called_once()  # transcribed once, redrafted from that
                self.assertIn("Sound like us.", ask.call_args[0][0])
                self.assertIn("shorter", ask.call_args[0][0])
                listed = {v["id"]: v for v in cli.videos()}
                self.assertEqual((listed[vid]["shelf"], listed[vid]["reviewed"], listed[vid]["captions"]["tiktok"]), ("Drafts", False, answer["tiktok"]))
                self.assertFalse(list((d / "drive" / "Videos" / "Unposted").iterdir()))  # nothing on Drive until it's saved
                vid = cli.save_video(vid, "Big toss", {**answer, "instagram": "Mine"}, ["Bundle (2026)"])
                p = cli.video_path(vid)
                self.assertEqual(vid.split("/")[0], "Unposted")
                self.assertFalse(draft.exists())
                self.assertEqual(sorted(f.name for f in p.iterdir()), ["Big toss-Cover.jpg", "Big toss.mp4", "Captions.txt", "_info"])
                self.assertIn("INSTAGRAM\nMine", (p / "Captions.txt").read_text())
                self.assertEqual(cli.load(cli.CAPTION_EDITS), [{"platform": "instagram", "drafted": answer["instagram"], "final": "Mine"}])  # what teaches later drafts
                cli.save_video(vid, "Big toss", {**answer, "instagram": "Mine"}, [])
                self.assertEqual(len(cli.load(cli.CAPTION_EDITS)), 1)  # saving again isn't another lesson
                with mock.patch.object(brief, "claude_json", return_value=answer) as ask:
                    brief.captions("t", "s", [])
                self.assertIn('they made it "Mine"', ask.call_args[0][0])
                # dropped into Unposted by hand: found, then given a folder when captioned
                loose = cli.VIDEOS / "Unposted" / "From phone.MOV"
                loose.write_bytes(b"video")
                (cli.VIDEOS / "Unposted" / "notes.txt").write_text("x")
                self.assertEqual({v["title"]: bool(v["captions"]) for v in cli.videos()}, {"From phone": False, "Big toss": True})
                with mock.patch.object(cli, "transcribe", return_value=([], [])), mock.patch.object(brief, "claude_json", return_value=answer):
                    got = cli.caption_video(loose)["id"]
                self.assertEqual(got, "Unposted/From phone")
                self.assertTrue((cli.video_path(got) / "From phone.MOV").exists())
                self.assertEqual(cli.move_video(vid, "Posted").split("/")[0], "Posted")
                for bad in ("Unposted/..", "Unposted/", "Library/x", "../x", "Unposted/.hidden", None):
                    with self.assertRaises(ValueError):
                        cli.video_path(bad)
                with self.assertRaises(ValueError):
                    cli.move_video(got, "Drafts")
                cli.delete_video(got)
                self.assertEqual([v["title"] for v in cli.videos()], ["Big toss"])
                with mock.patch.object(brief, "claude_json", return_value={"instagram": "", "tiktok": "x"}), self.assertRaises(RuntimeError):
                    brief.captions("t", "s", [])

    def test_one_computer_never_touches_another_computers_footage(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            with mock.patch.multiple(cli, LIBRARY=d / "shared" / "Projects", STAGING=d / "stage", INBOX=d / "inbox"):
                theirs = cli.LIBRARY / "theirs" / "raw"  # another computer's, half copied in
                theirs.mkdir(parents=True)
                (theirs / "v.mov").write_bytes(b"x")
                lost = cli.new_project("lost")  # interrupted here: goes back to the inbox
                (lost / "raw" / "w.mov").write_bytes(b"y")
                done = cli.new_project("done")  # transcribed here, but never reached the shared folder
                (done / "raw" / "z.mov").write_bytes(b"z")
                cli.save(done / "project.json", {"description": "A toss", "clips": [], "tags": []})
                cli.rescue()
                self.assertTrue((theirs / "v.mov").exists())
                self.assertTrue((cli.INBOX / "w.mov").exists())
                self.assertTrue((cli.LIBRARY / "done_a-toss" / "raw" / "z.mov").exists())
                self.assertEqual(list(cli.STAGING.iterdir()), [])

    def test_a_saved_bundle_sorts_without_cutting_again(self):
        import urllib.error
        import urllib.request
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            url, view = self.serve(d)
            post = lambda body: urllib.request.urlopen(urllib.request.Request(url + "/api/sort-bundle", json.dumps(body).encode(), {"Content-Type": "application/json"}))
            f = d / "final" / "Used" / "Mine (2026)" / "_info" / "01 a.json"
            f.parent.mkdir(parents=True)
            cli.save(f, {"name": "", "tags": ["mine"], "duration": 2, "words": []})
            with mock.patch.object(cli, "finalize", side_effect=AssertionError("nothing is cut")):
                post({"folder": "Mine (2026)", "sort": {"mode": "talking"}})
                self.assertEqual((cli.load(f)["reusable"], cli.load(f)["tags"]), (False, ["mine", "talking head"]))
                post({"folder": "Mine (2026)", "sort": {"mode": "action", "tags": ["gameplay"]}})  # a change of mind leaves no trace of the old sort
                self.assertEqual((cli.load(f)["reusable"], cli.load(f)["tags"]), (True, ["mine", "gameplay"]))
            for bad in ({"folder": "Mine (2026)"}, {"folder": "Nope", "sort": {"mode": "talking"}}, {"folder": "..", "sort": {"mode": "talking"}}):
                with self.assertRaises(urllib.error.HTTPError):
                    post(bad)
            view.SAVES.append({"project": "x", "state": "saving"})
            self.addCleanup(view.SAVES.clear)
            with self.assertRaises(urllib.error.HTTPError):
                post({"folder": "Mine (2026)", "sort": {"mode": "talking"}})
            self.assertTrue(cli.load(f)["reusable"])

    def test_deleting_takes_the_clips_out_of_the_library(self):
        import urllib.error
        import urllib.request
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            url, view = self.serve(d)
            post = lambda path, body: urllib.request.urlopen(urllib.request.Request(url + path, json.dumps(body).encode(), {"Content-Type": "application/json"}))
            for shelf, folder in (("Used", "Mine (2026)"), ("Unused", "Other (2026)"), ("Unused", "Lone (2026)")):
                (d / "final" / shelf / folder / "_info").mkdir(parents=True)
            self.project(d)
            cli.save(d / "lib" / "p" / "project.json", {**cli.load(d / "lib" / "p" / "project.json"), "library_folder": "Mine (2026)"})
            with mock.patch("nip.view.library_answers", return_value=False):  # Drive stalled: nothing is half deleted
                with self.assertRaises(urllib.error.HTTPError):
                    post("/api/clear/p", {})
            self.assertTrue((d / "lib" / "p").exists())
            post("/api/clear/p", {})
            self.assertEqual(sorted(f.name for f in (d / "bin").iterdir()), ["Mine (2026)", "p"])  # a local library goes to the Trash too
            self.assertFalse((d / "final" / "Used" / "Mine (2026)").exists())
            self.assertTrue((d / "final" / "Unused" / "Other (2026)").exists())
            post("/api/clear-bundle", {"folder": "Lone (2026)"})
            self.assertFalse((d / "final" / "Unused" / "Lone (2026)").exists())
            for bad in ("", "..", ".", "Unknown", None):  # never the shelf or the library itself
                post("/api/clear-bundle", {"folder": bad})
            self.assertTrue((d / "final" / "Unused" / "Other (2026)" / "_info").exists())

    def test_the_drive_inbox_empties_into_the_local_one(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            drive = d / "drive" / "Inbox"
            (drive / "Shoot").mkdir(parents=True)
            with mock.patch.multiple(cli, HOME=d, INBOX=d / "inbox", FINAL=d / "drive" / "Library", DRIVE_INBOX=drive), mock.patch.object(cli, "settled", lambda p: p.name != "uploading.mov"):
                for f in ("a.mov", "uploading.mov", "note.txt", "Shoot/b.mov", "Shoot/c.MP4", "Shoot/photo.jpg"):
                    (drive / f).write_bytes(f.encode())
                (d / "inbox").mkdir()
                (d / "inbox" / "a.mov").write_bytes(b"already here")
                with mock.patch.object(cli.shutil, "copy2", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        cli.fetch()
                self.assertTrue((drive / "a.mov").exists())  # nothing leaves Drive until it's here
                cli.fetch()
                self.assertEqual(sorted(str(f.relative_to(d / "inbox")) for f in (d / "inbox").rglob("*") if f.is_file()), ["Shoot/b.mov", "Shoot/c.MP4", "a 2.mov", "a.mov"])
                self.assertEqual((d / "inbox" / "a 2.mov").read_bytes(), b"a.mov")
                self.assertEqual(sorted(str(f.relative_to(drive)) for f in drive.rglob("*") if f.is_file()), ["Shoot/photo.jpg", "note.txt", "uploading.mov"])
                self.assertFalse((d / ".fetching").exists())
            with mock.patch.multiple(cli, FINAL=d / "gone" / "Library", DRIVE_INBOX=d / "gone" / "Inbox"):  # Drive not running
                cli.fetch()
                self.assertFalse((d / "gone").exists())

    def serve(self, d):
        import threading
        import nip.view as view
        patch = mock.patch.multiple(cli, LIBRARY=d / "lib", STAGING=d / "stage", INBOX=d / "inbox", FINAL=d / "final", HANDOFFS=d / "handoffs", INDEX=d / "index.json", TRASH=d / "bin", HOME=d)
        patch.start()
        self.addCleanup(patch.stop)
        server = view.ThreadingHTTPServer(("127.0.0.1", 0), view.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}", view

    def project(self, d, name="p", words=()):
        p = d / "lib" / name
        (p / "raw").mkdir(parents=True)
        (p / "raw" / "v.mov").write_bytes(b"x")
        cli.save(p / "project.json", {"description": "A video", "tags": [], "clips": ["v"], "stage": "processing"})
        cli.save(p / "v.nip.json", {"source": "v.mov", "duration": 4.0, "words": list(words), "edit": build_edit(list(words), 4.0)})
        return p

    def test_only_this_page_can_post(self):
        import urllib.error
        import urllib.request
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "lib").mkdir()
            base, _ = self.serve(d)
            self.project(d)
            ask = lambda **h: urllib.request.urlopen(urllib.request.Request(base + "/api/clear/p", data=b"{}", headers=h))
            for bad in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Host": "evil.example"}):
                with self.assertRaises(urllib.error.HTTPError):
                    ask(**bad)
            self.assertTrue((d / "lib" / "p").exists())
            (d / "bin").mkdir()
            self.assertEqual(ask(Origin=base).status, 200)  # the page itself
            self.assertFalse((d / "lib" / "p").exists())

    def test_saving_footage_cant_be_changed(self):
        import urllib.error
        import urllib.request
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "lib").mkdir()
            base, view = self.serve(d)
            self.project(d)
            view.SAVES[:] = [{"project": "p", "state": "saving"}]
            self.addCleanup(view.SAVES.clear)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(urllib.request.Request(base + "/api/cuts/p/v", data=json.dumps({"action": "cut", "start": 1, "end": 2}).encode()))
            self.assertIn("being saved", json.loads(cm.exception.read())["error"])

    def test_one_bad_project_or_clip_hides_nothing_else(self):
        import urllib.request
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "lib").mkdir()
            base, view = self.serve(d)
            self.project(d)
            self.project(d, "broken")
            (d / "lib" / "broken" / "v.nip.json").write_text("{half a fi")
            self.assertEqual([c["name"] for c in json.load(urllib.request.urlopen(base + "/api/projects"))], ["p"])
            for name, text in (("good", {"project": "p", "source": "v.mov", "tags": [], "words": []}), ("bad", None)):
                f = d / "final" / "Unused" / "b" / "_info" / f"{name}.json"
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(json.dumps(text) if text else "{half")
            view.scan_library()
            self.assertEqual([c["stem"] for c in cli.load(cli.INDEX).values()], ["good"])

    def test_saves_are_whole_and_lost_footage_returns_to_the_inbox(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            with mock.patch.multiple(cli, LIBRARY=d / "lib", STAGING=d / "stage", INBOX=d / "inbox"):
                f = d / "a.json"
                cli.save(f, {"a": 1})
                with mock.patch("os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                    cli.save(f, {"a": 2})
                self.assertEqual(cli.load(f), {"a": 1})  # a failed save leaves the last good one
                (d / "stage" / "stopped" / "raw").mkdir(parents=True)
                (d / "stage" / "stopped" / "raw" / "v.MOV").write_bytes(b"x")
                (d / "stage" / "stopped" / "v.nip.json").write_text("{}")
                (d / "lib" / "fine" / "raw").mkdir(parents=True)
                (d / "lib" / "fine" / "project.json").write_text("{}")
                cli.rescue()
                self.assertTrue((d / "inbox" / "v.MOV").exists())
                self.assertEqual([p.name for p in (d / "lib").iterdir()], ["fine"])
                self.assertEqual(list((d / "stage").iterdir()), [])

    def test_nip_on_the_home_screen_is_checked(self):
        projects = [{"name": "p", "description": "Printers", "stage": "completed", "filmed": 60, "kept": 30, "tags": ["farm"], "said": "my print farm"}]
        clips = [{"project": "p", "stem": "01 a", "name": "Throw", "bundle": "Printers", "duration": 3.0, "tags": [], "text": "watch this", "used": False}]
        answer = {"reply": "Found it.", "clips": [0, 7], "projects": ["p", "nope"], "actions": [
            {"action": "pick", "project": "", "clips": [0], "text": ""}, {"action": "mark_used", "project": "p", "clips": [], "text": ""},
            {"action": "mark_used", "project": "nope", "clips": [], "text": ""}, {"action": "delete", "project": "p", "clips": [], "text": ""},
            {"action": "move", "project": "p", "clips": [], "text": "completed"}, {"action": "tag", "project": "", "clips": [9], "text": "x"}]}
        with mock.patch.object(brief, "claude_json", return_value=answer) as ask:
            r = brief.assist("find my throw", [{"role": "you", "text": "hi"}], "Library", projects, clips)
        sent = ask.call_args.args[0]
        self.assertIn('[0] title="Throw"', sent)
        self.assertIn('said="my print farm"', sent)
        self.assertIn("you: hi", sent)
        self.assertEqual((r["clips"], r["projects"]), (["p/01 a"], ["p"]))  # only what exists
        self.assertEqual([a["action"] for a in r["actions"]], ["pick", "mark_used", "delete"])  # delete asks in the page; a move can't skip Mark Complete
        self.assertEqual(r["actions"][0]["clips"], ["p/01 a"])
        self.assertIn("3 of that couldn't be done", r["reply"])
        act = lambda **k: {"action": "", "project": "", "projects": [], "video": "", "clips": [], "text": "", **k}
        projects = [{**projects[0], "stems": ["a"]}, {**projects[0], "name": "q", "stems": ["b", "c"]}]
        answer = {"reply": "", "clips": [], "projects": [], "actions": [
            act(action="set_use", clips=[0], text="one-off"), act(action="set_use", clips=[0], text="maybe"), act(action="untag", clips=[0]),
            act(action="note", project="p", text="cut it"), act(action="note", project="q", text="cut it"), act(action="note", project="q", video="c", text="cut it"),
            act(action="bundle", projects=["p", "q", "nope"], text="Both"), act(action="bundle", projects=["p"], text="One"), act(action="complete", project="p"), act(action="unpick")]}
        with mock.patch.object(brief, "claude_json", return_value=answer):
            r = brief.assist("do it", [], "Library", projects, clips)
        self.assertEqual([(a["action"], a["video"]) for a in r["actions"]], [("set_use", ""), ("note", "a"), ("note", "c"), ("bundle", ""), ("unpick", "")])
        self.assertEqual(r["actions"][3]["projects"], ["p", "q"])

    def test_nip_is_told_everything_it_can_do_and_the_page_can_do_it(self):
        page = (Path(cli.__file__).parent / "viewer.html").read_text()
        for name in brief.ASSIST_ACTIONS:
            self.assertIn(f"- {name} (", brief.ASSIST_SYSTEM)
            self.assertRegex(page, rf"a\.action === '{name}'")

    def test_nip_route_checks_the_message(self):
        import urllib.error
        import urllib.request
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "lib").mkdir()
            base, _ = self.serve(d)
            self.project(d, words=[{"w": "hello", "start": 1.0, "end": 1.5}])
            post = lambda b: urllib.request.urlopen(urllib.request.Request(base + "/api/nip", data=json.dumps(b).encode()))
            for bad in ({"message": ""}, {"message": "x" * 2001}, {"message": "hi", "history": "no"}):
                with self.assertRaises(urllib.error.HTTPError):
                    post(bad)
            said = {"reply": "Hi.", "clips": [], "projects": [], "actions": []}
            with mock.patch.object(brief, "claude_json", return_value=said) as ask:
                self.assertEqual(json.load(post({"message": "hi", "view": "Inbox"}))["reply"], "Hi.")
            self.assertIn("hello", ask.call_args.args[0])

    def test_a_failed_swap_keeps_the_old_clips(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            with mock.patch.multiple(cli, LIBRARY=d / "lib", STAGING=d / "stage", FINAL=d / "final", HOME=d):
                proj = self.project(d)
                c = cli.load(proj / "v.nip.json")
                cli.add_cut(c, 0.0, 4.0, "my_keeps")
                cli.save(proj / "v.nip.json", c)
                old = d / "final" / "Unused" / "p"
                old.mkdir(parents=True)
                (old / "01 old.mov").write_bytes(b"old")
                real = Path.rename

                def rename(self, target):
                    if self.name.endswith(".building"):
                        raise OSError("Drive said no")
                    return real(self, target)
                fake = lambda src, a, b, out: out.write_bytes(b"new")
                make = lambda clip, name: None
                with mock.patch.object(Path, "rename", rename), mock.patch.object(cli, "copy_clip", fake), mock.patch.object(cli, "preview", make), mock.patch.object(cli, "camera", return_value=[]), self.assertRaises(OSError):
                    cli.finalize(proj)
                self.assertTrue((old / "01 old.mov").exists())


class Page(unittest.TestCase):
    """The tests can't run the page, so a slip in its script blanks the app. Catch the two kinds that have."""
    page = (Path(__file__).parent.parent / "nip" / "viewer.html").read_text()

    def test_every_element_the_script_uses_exists(self):
        import re
        self.assertEqual(sorted(set(re.findall(r"\$\('#([\w-]+)'\)", self.page)) - set(re.findall(r'id="([\w-]+)"', self.page))), [])

    @unittest.skipUnless(shutil.which("osascript"), "needs macOS's JavaScript")
    def test_the_script_parses(self):
        src = self.page[self.page.rindex("<script>") + 8:self.page.rindex("</script>")]
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "check.js"
            f.write_text(f"new Function({json.dumps(src)}); 'ok'")
            r = subprocess.run(["osascript", "-l", "JavaScript", str(f)], capture_output=True, text=True)
        self.assertEqual((r.stdout.strip(), r.stderr), ("ok", ""))


class Ideas(unittest.TestCase):
    """Ideas are files, so Footage Flow and Claude's Drive connector work on the same ones."""
    def folder(self, d):
        patch = mock.patch.object(ideas, "FOLDER", Path(d))
        patch.start()
        self.addCleanup(patch.stop)

    def test_add_and_update_write_the_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.folder(d)
            cli.save(Path(d) / "VI-009 b.json", {"id": "VI-009", "idea": "b"})
            new = ideas.add({"idea": "A/ toss", "bundles": ["p1", "p1", " "]})
            self.assertEqual(new, "VI-010")
            ideas.update(new, {"status": "In progress", "videos": ["V1"]})
            got = {i["id"]: i for i in ideas.read()}[new]
            self.assertEqual((got["idea"], got["status"], got["bundles"], got["videos"]), ("A/ toss", "In progress", ["p1"], ["V1"]))
            self.assertTrue((Path(d) / "VI-010 A toss.json").exists())
            self.assertTrue((Path(d) / "How to add ideas.txt").exists())  # what Claude reads to know the format
            with self.assertRaisesRegex(ValueError, "isn’t there"):
                ideas.update("VI-404", {"status": "Idea"})
            ideas.delete(new)
            self.assertEqual([i["id"] for i in ideas.read()], ["VI-009"])
            with self.assertRaisesRegex(ValueError, "isn’t there"):
                ideas.delete(new)

    def test_what_claude_adds_shows_up_and_the_newest_copy_wins(self):
        with tempfile.TemporaryDirectory() as d:
            self.folder(d)
            f = Path(d)
            (f / "bare.json").write_text('{"idea": "From my phone"}')  # all Claude has to write
            (f / "half.json").write_text('{"idea": ')  # still syncing
            (f / "no title.json").write_text('{"notes": "x"}')
            (f / "list.json").write_text('[1]')
            (f / "Doc made by mistake.gdoc").write_text("{}")
            got = ideas.read()
            self.assertEqual([(i["id"], i["idea"], i["status"], i["bundles"]) for i in got], [("bare", "From my phone", "Idea", [])])
            ideas.update("bare", {"status": "Complete"})
            self.assertEqual(ideas.read()[0]["status"], "Complete")
            old, new = f / "VI-001 old.json", f / "edited by Claude.json"
            cli.save(old, {"id": "VI-001", "idea": "Old wording"})
            cli.save(new, {"id": "VI-001", "idea": "New wording"})
            os.utime(old, (1, 1))
            self.assertEqual([i["idea"] for i in ideas.read() if i["id"] == "VI-001"], ["New wording"])
            self.assertFalse(old.exists())
            self.assertEqual(ideas.add({"idea": "next"}), "VI-002")

    def test_bad_input_is_refused(self):
        for body in ({"status": "Done"}, {"bundles": "x"}, {"idea": "  "}):
            with self.assertRaises(ValueError):
                ideas.clean(body)
        with self.assertRaises(ValueError):
            ideas.clean({"notes": "x"}, new=True)


class Photos(unittest.TestCase):
    def test_inbox_photos_are_grouped_named_and_saved_whole(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            local, drive, photos = d / "inbox", d / "Drive Inbox", d / "Photos"
            (drive / "Party").mkdir(parents=True)
            local.mkdir()
            for f in (drive / "a.HEIC", drive / "b.jpg", drive / "Party" / "c.png", local / "d.webp"):
                f.write_bytes(b"x" * 10)
            (drive / "clip.mov").write_bytes(b"v")  # videos are left for the video inbox
            with mock.patch.multiple(cli, INBOX=local, DRIVE_INBOX=drive, PHOTOS=photos), mock.patch.object(cli, "settled", return_value=True):
                groups = {g["id"]: g for g in cli.photo_groups()}
                self.assertEqual({k: (g["name"], g["files"]) for k, g in groups.items()},
                                 {"local/": ("", ["d.webp"]), "drive/": ("", ["a.HEIC", "b.jpg"]), "drive/Party": ("Party", ["c.png"])})
                r = cli.save_photos("drive/", "Christmas Linderball!")
                self.assertEqual(r["count"], 2)
                self.assertRegex(r["folder"], r"^Christmas Linderball \(\d{4}-\d\d-\d\d\)$")
                self.assertEqual(sorted(f.name for f in (photos / r["folder"]).iterdir()), ["a.HEIC", "b.jpg"])
                self.assertEqual(sorted(f.name for f in drive.iterdir()), ["Party", "clip.mov"])
                cli.save_photos("drive/Party", "Party")
                self.assertFalse((drive / "Party").exists())  # an emptied folder goes; the inbox itself stays
                for bad in (("drive/../x", "n"), ("nowhere/", "n"), ("local/", "  ")):
                    with self.assertRaises(ValueError):
                        cli.save_photos(*bad)
                self.assertTrue((local / "d.webp").exists())

    def test_heic_becomes_jpeg_where_sips_can_convert_it(self):
        def sips(cmd, **_):
            Path(cmd[-1]).write_bytes(b"jpeg")
            return subprocess.CompletedProcess(cmd, 0)
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for f in ("a.HEIC", "b.heic", "b.jpg"):
                (d / "inbox" / f).parent.mkdir(exist_ok=True)
                (d / "inbox" / f).write_bytes(b"x")
            with mock.patch.multiple(cli, INBOX=d / "inbox", DRIVE_INBOX=None, PHOTOS=d / "Photos"), mock.patch.object(cli, "settled", return_value=True), \
                    mock.patch.object(cli.shutil, "which", return_value="/usr/bin/sips"), mock.patch.object(cli.subprocess, "run", side_effect=sips):
                r = cli.save_photos("local/", "Snow")
            self.assertEqual(sorted(f.name for f in (d / "Photos" / r["folder"]).iterdir()), ["a.jpg", "b.heic", "b.jpg"])  # b.heic would collide
            self.assertEqual((d / "Photos" / r["folder"] / "a.jpg").read_bytes(), b"jpeg")


if __name__ == "__main__":
    unittest.main()
