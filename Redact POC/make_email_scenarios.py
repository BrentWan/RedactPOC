"""Create a separate fictional email corpus. Never overwrites existing data."""
from email.message import EmailMessage
from pathlib import Path

from aspose.email_foss.msg import MapiMessage

OUTPUT = Path(__file__).resolve().parent.parent / "Synthetic Test Data" / "Email POC scenarios"

# Each entry is (subject, body); the first is the outer message.
SCENARIOS = {
    "01 - Activities planning": [
        ("Autumn activities programme", """Hello activities team,

We are planning the autumn programme at Harbour View and I would like to bring together
the suggestions from the last residents' meeting. The most popular ideas were a weekly
gardening session, an accessible music afternoon and a short trip to the coastal
museum. Please check the minibus availability before we promise any dates.

The garden group has asked for raised planters so that people can take part while
seated. I have requested a quote for materials and will bring it to the next budget
meeting. If the weather is poor, we can use the conservatory for seed planting.

For the music afternoon, please ask the volunteers whether they can set up chairs and
provide refreshments. We should publish the draft programme in large print and invite
feedback before we make bookings. No individual support plans are included in this
message; the purpose is to agree the timetable and shared resources.

Please send your comments by Friday, including any access or transport considerations.
The draft is not final until the service manager confirms the budget.

Thank you,
Activities coordinator"""),
    ],
    "02 - Staff member in wider rota discussion": [
        ("Rota, recruitment and training priorities", """Hello team,

The revised rota will start on Monday and is intended to give the morning shift
enough time for handover. Please check your own availability and let the senior on
duty know about any planned leave by Thursday. Bank staff will cover the remaining
gaps while the recruitment process is underway.

The previous Tuesday pattern included shifts assigned to James Joe. That historical
reference is included so the planner can explain why the cover arrangement changed;
the main purpose of this message is the current service rota, recruitment and training.
We have also asked the training coordinator for dates for fire safety refreshers.

In the attached earlier message, the manager explains how the change was agreed.
Please check both the proposed rota and the training calendar, and flag anything
that would affect continuity of support. Do not treat this draft as an instruction
to change a person's care arrangements.

Regards,
Service manager"""),
        ("Earlier rota handover", """Hello,

Following last week's staffing meeting, please transfer the Tuesday rota notes into
the current planning workbook. James Joe had previously covered this shift; the
bank team will cover it until a permanent appointment is made.

The meeting also agreed to publish a clear handover time and to check that each shift
includes a person trained to lead an evacuation. Recruitment dates are provisional.
Please keep the historic rota in the restricted staff archive and circulate only the
new draft to the current team.

Thanks,
Deputy manager"""),
    ],
    "03 - Clinical chain": [
        ("Review of support after recent falls", """Dear clinical liaison,

I am writing about April Dunning after two recent falls at Harbour View. The team
has recorded the times and circumstances in the service log and would appreciate
advice on whether the planned review should be brought forward. April has agreed
that the team can ask her practice for guidance.

The first fall occurred when she stood up after lunch and the second happened in the
hallway the following morning. Staff remained with her, checked for injury and followed
the current escalation plan. She described feeling dizzy, but was able to explain
what had happened. The senior on duty has updated the relevant support notes.

The attached correspondence contains earlier discussions with the practice, a pharmacy
query and the proposed review arrangements. Please consider the whole chain before
responding, as the later message contains an important change to the original plan.
The surgery contact details are included for coordination and should not be removed
merely because they appear in this message.

Kind regards,
Service manager"""),
        ("Practice response and follow-up", """Dear service manager,

Thank you for the detailed account. Please continue to record the time of each episode
and whether dizziness occurs on standing. We have offered April a review appointment
and will confirm the time through the usual contact route.

Until that review, follow the existing care plan and seek urgent advice if her condition
changes significantly. The pharmacy query attached below concerns the timing of her
current prescription; it is not an instruction to make a medication change.

Best wishes,
Practice liaison"""),
        ("Pharmacy question", """Hello practice team,

The service has asked whether the timing of April Dunning's prescription might
be contributing to the dizziness described in the attached report. Please confirm
what information the clinician needs for the review. We have not advised the service
to alter any dose, and the current administration record should remain in use.

The team will bring the recent observations and the current medicine list to the
appointment. Please contact the service if a different arrangement is needed.

Regards,
Pharmacy liaison"""),
        ("Initial observation", """Hello,

This note records the team's initial observation before the review was requested.
April Dunning reported feeling light-headed when she stood up. A colleague stayed
with her and contacted the senior on duty. The team recorded the episode in the
appropriate care record and continued the agreed monitoring plan.

Please retain this message with the later correspondence so that the clinician can
see how the sequence developed. It contains sensitive health information.

Thank you,
Support team"""),
    ],
    "04 - Former resident five nested levels": [
        ("Life-story material for April Dunning", """Hello records team,

We are checking the collection of life-story material for April Dunning before
the proposed service handover. The material describes her preferences and the way
she likes staff to introduce themselves. It does not replace her current support plan.

The attached chain contains contributions gathered over several conversations. Some
of the details are repeated because each contributor forwarded an earlier message.
Please read the chain in order rather than assuming that each message concerns a
different person. We also need to preserve the distinction between April's own
preferences and general suggestions for the activities programme.

The purpose of this conversation is primarily to assemble April's personal
life-story record. If it is considered for sharing, check the former-resident rule
against the current reference list and consider whether removing a name alone would
actually prevent identification. No automatic transfer has been approved.

Many thanks,
Records coordinator"""),
        ("Family contribution", """Hello records team,

April Dunning's niece has shared a few details for the life-story collection.
April enjoyed sewing and liked attending local dances. The family has asked that
the account be checked with April before it is treated as complete.

The earlier email contains information from the activities coordinator. Please
keep the account respectful and avoid adding assumptions about her preferences.

Best wishes,
Family liaison"""),
        ("Activities coordinator notes", """Hello,

April Dunning usually enjoys listening to the radio in the morning and has shown
an interest in the garden group. These are preferences reported during activities,
not obligations or a substitute for asking her on the day.

The earlier correspondence contains a note about how staff can introduce themselves.
Please check that these details remain accurate before using them in any new plan.

Regards,
Activities coordinator"""),
        ("Communication preferences", """Hello,

April Dunning has said that she prefers staff to knock and introduce themselves
before entering her room. The team should offer her time to respond and explain the
purpose of a visit. These preferences belong in her individual record, not a general
instruction to apply the same approach to every resident.

An earlier message records who gathered this information.

Thank you,
Senior support worker"""),
        ("Collection arrangements", """Hello,

I have arranged a conversation with April Dunning to check the notes gathered
by staff and family. The meeting is intended to ensure that her own views are
represented and that the life-story record is accurate.

The attached initial request explains why the collection was started. Please send
any corrections through the records coordinator rather than circulating drafts.

Regards,
Key worker"""),
        ("Initial request", """Hello records team,

Please start a life-story collection for April Dunning. The aim is to capture
her interests and communication preferences in her own words where possible.
Ask before adding contributions from other people, and keep drafts in the agreed
restricted location while they are being checked.

The collection should be reviewed with April and updated if her preferences
change. It is an individual personal record and should not be treated as a general
service newsletter.

Best wishes,
Service manager"""),
    ],
    "05 - Beyond the nesting limit": [
        (f"Escalation chain - message {level}", f"""Hello review team,

This is message {level} in a forwarding chain about organising a service
handover. The sender is asking the next reviewer to check the attached earlier message
before deciding whether the full conversation may be shared. The surrounding discussion
covers meeting arrangements, a draft checklist and the need to keep source records intact.

Please do not conclude that the complete chain is safe based only on this message. The
attached correspondence continues below this level and could contain different information.
If the processing limit prevents the complete chain from being inspected, the item must
remain unshared and be referred for a decision rather than silently dropping the rest.

Thanks,
Review coordinator""")
        for level in range(7)
    ],
}


def build_eml(messages):
    child = None
    for subject, body in reversed(messages):
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = "Service Team <team@example.invalid>"
        message["To"] = "Records Team <records@example.invalid>"
        message["Date"] = "Thu, 03 Dec 2026 10:00:00 +0000"
        message.set_content(body)
        if child is not None:
            message.add_attachment(child, filename="previous-message.eml")
        child = message
    return child


def build_msg(messages):
    child = None
    for subject, body in reversed(messages):
        message = MapiMessage.create(subject, body)
        message.add_recipient("records@example.invalid", display_name="Records Team")
        if child is not None:
            message.add_embedded_message_attachment(child, filename="previous-message.msg")
        child = message
    return child


def main():
    OUTPUT.mkdir(parents=True, exist_ok=False)
    for name, messages in SCENARIOS.items():
        (OUTPUT / f"{name}.eml").write_bytes(bytes(build_eml(messages)))
        build_msg(messages).save(OUTPUT / f"{name}.msg")
    print(f"Created {len(SCENARIOS)} EML and {len(SCENARIOS)} MSG files in {OUTPUT}")


if __name__ == "__main__":
    main()
