"""adapt_guard: placeholder text only (never realistic answer prose)."""

from internbot.adapt_guard import (
    MAX_INSERTED_RUN, check, copied_runs, proposal_segments, source_segments, tokenize,
)

# ~80 words of obvious placeholder prose, in three "sentences" per paragraph.
SRC_A = (
    "At Oldco I build a blue widget for the gadget lab. The widget uses a small gear "
    "and a long spring to move the lever. I test the widget every week and log each "
    "result in a green notebook. When the spring breaks I replace it and test again. "
    "The lab manager likes the widget because it is cheap and simple. I learn that "
    "small parts matter and that a careful log saves time later in the project."
)
SRC_B = (
    "In the robot club we paint the red frame and mount four wheels on the base. "
    "We drive the robot around the gym and count how many cones it knocks over. "
    "Our team does not win the contest but we finish every round."
)
NAMES = {"Acme Robotics", "Firmware Intern"}


def test_identical_text_passes():
    r = check([SRC_A], SRC_A)
    assert r.accepted and r.new_word_ratio == 0 and not r.inserted and not r.deleted


def test_name_swap_passes_and_names_do_not_count():
    prop = SRC_A.replace("At Oldco", "At Acme Robotics")
    r = check([SRC_A], prop, posting_names=NAMES)
    assert r.accepted, r.reasons
    assert r.new_word_ratio == 0
    assert [s.text for s in r.names] == ["Acme Robotics"]
    assert any(d.text == "Oldco" for d in r.deleted)


def test_without_posting_names_the_swap_counts_as_inserted():
    prop = SRC_A.replace("At Oldco", "At Acme Robotics")
    r = check([SRC_A], prop)
    assert [s.text for s in r.inserted] == ["Acme Robotics"]


def test_tense_change_passes():
    past = (
        "At Oldco I built a blue widget for the gadget lab. The widget used a small gear "
        "and a long spring to move the lever. I tested the widget every week and logged each "
        "result in a green notebook. When the spring broke I replaced it and tested again. "
        "The lab manager liked the widget because it was cheap and simple. I learned that "
        "small parts matter and that a careful log saves time later in the project."
    )
    r = check([SRC_A], past)
    assert r.accepted, r.reasons
    assert r.longest_run <= 2


def test_person_change_passes():
    r = check([SRC_B], SRC_B.replace("we paint", "I paint").replace("We drive", "I drive"))
    assert r.accepted, r.reasons


def test_cutting_sentences_and_words_passes():
    cut = (
        "At Oldco I build a blue widget for the gadget lab. I test the widget every week "
        "and log each result. The lab manager likes the widget because it is cheap."
    )
    r = check([SRC_A], cut)
    assert r.accepted, r.reasons
    assert r.new_word_ratio == 0
    assert any("spring" in d.text for d in r.deleted)


def test_reordering_sentences_passes():
    sents = [s.strip() + "." for s in SRC_A.split(".") if s.strip()]
    r = check([SRC_A], " ".join(reversed(sents)))
    assert r.accepted, r.reasons
    assert r.new_word_ratio == 0


def test_join_of_two_sources_with_few_connectors_passes():
    prop = (
        "At Oldco I build a blue widget for the gadget lab. I test the widget every week "
        "and log each result in a green notebook. Outside of that lab, in the robot club "
        "we paint the red frame and mount four wheels on the base."
    )
    r = check([SRC_A, SRC_B], prop)
    assert r.accepted, r.reasons
    # "lab" may align to a nearby source word; either way only the connector is new.
    assert [s.text for s in r.inserted] in (["Outside of that lab"], ["Outside of that"])


def test_new_sentence_fails():
    prop = SRC_A + " Purple elephants juggle seven quiet moons over a sleepy harbor town."
    r = check([SRC_A], prop)
    assert not r.accepted
    assert any("inserted run" in x for x in r.reasons)


def test_seven_word_insertion_fails_six_passes():
    base = "At Oldco I build a blue widget for the gadget lab."
    tail = " The widget uses a small gear and a long spring to move the lever."
    src = base + tail + " " + SRC_B
    six = "zip zap zop zup zep zyp"
    seven = six + " zog"
    ok = check([src], base + " " + six + tail + " " + SRC_B)
    bad = check([src], base + " " + seven + tail + " " + SRC_B)
    assert ok.accepted and ok.longest_run == MAX_INSERTED_RUN, ok.reasons
    assert not bad.accepted and bad.longest_run == MAX_INSERTED_RUN + 1


def test_posting_names_inside_a_run_do_not_count_toward_it():
    src = SRC_A + " " + SRC_B
    prop = SRC_A + " so as a Firmware Intern at Acme Robotics I would " + SRC_B
    r = check([src], prop, posting_names=NAMES)
    # "so as a ... at ... I would" -> 6 non-name words (I/a may anchor; at most 6)
    assert r.longest_run <= MAX_INSERTED_RUN, r.reasons
    assert {s.text for s in r.names} == {"Firmware Intern", "Acme Robotics"}


def test_many_small_insertions_exceed_ratio():
    words = SRC_A.split()
    noisy = []
    for i, w in enumerate(words):
        noisy.append(w)
        if i % 5 == 4:
            noisy.append(f"blip{i}x")  # letters+digits: unique, not a "number"
    r = check([SRC_A], " ".join(noisy))
    assert not r.accepted
    assert any("not from your text" in x for x in r.reasons)
    assert r.longest_run == 1


def test_sentence_made_of_source_words_in_new_order_is_inserted():
    # Every word occurs in SRC_A, but scrambled into a new claim.
    prop = SRC_A + " Manager learn small widget spring notebook lever gear cheap."
    r = check([SRC_A], prop)
    assert not r.accepted


def test_changed_number_fails():
    src = "The robot knocks over 3 cones in round 2 and the team finishes the day."
    r = check([src], src.replace("3 cones", "12 cones"))
    assert not r.accepted and any("new number" in x for x in r.reasons)


def test_inserted_negation_fails():
    r = check([SRC_A], SRC_A.replace("The lab manager likes", "The lab manager never likes"))
    assert not r.accepted and any("negation" in x for x in r.reasons)


def test_dropped_negation_from_kept_sentence_fails():
    r = check([SRC_B], SRC_B.replace("does not win", "does win"))
    assert not r.accepted and any("dropped" in x for x in r.reasons)


def test_dropping_whole_sentence_with_negation_passes():
    prop = SRC_B.split(" Our team")[0]
    r = check([SRC_B], prop)
    assert r.accepted, r.reasons


def test_talking_point_copy_is_flagged_not_rejected():
    tp = "small parts matter and a careful log saves time later in the project"
    r = check([SRC_A], SRC_A, talking_points=[tp, "unrelated fragment"])
    assert r.accepted
    assert r.talking_point_copies and r.warnings
    assert r.talking_point_copies[0].words >= 8


def test_short_overlap_with_talking_point_not_flagged():
    assert copied_runs(SRC_A, "blue widget for the gadget") == []


def test_empty_proposal_and_no_sources():
    assert not check([SRC_A], "  ").accepted
    assert not check([], SRC_A).accepted


def test_display_segments_round_trip():
    prop = SRC_A.replace("At Oldco", "At Acme Robotics") + " zip zap"
    r = check([SRC_A], prop, posting_names=NAMES)
    segs = proposal_segments(prop, r)
    assert "".join(t for t, _ in segs) == prop
    assert ("Acme Robotics", "name") in segs and ("zip zap", "ins") in segs
    src_segs = source_segments(SRC_A, 0, r)
    assert "".join(t for t, _ in src_segs) == SRC_A
    assert ("Oldco", "del") in src_segs


def test_char_offsets_point_into_proposal():
    prop = SRC_A + " zip zap zop"
    r = check([SRC_A], prop)
    for s in r.inserted:
        assert prop[s.start:s.end] == s.text


def test_tokenize_handles_curly_apostrophes():
    toks = tokenize("I didn’t stop")
    assert [t.norm for t in toks] == ["i", "didn't", "stop"]
