from app import reply_facts
from app.config import settings


def test_the_facts_and_the_rule_reach_the_prompt():
    block = reply_facts.prompt_block()
    assert settings.centre_facts in block and "State nothing else" in block


def test_invented_hours_and_prices_are_caught():
    assert "unsupplied_time" in reply_facts.problems("We open from 10:00 AM to 4:00 PM.")
    assert "unsupplied_price" in reply_facts.problems("A session costs £45.")


def test_the_centres_own_hours_and_the_writers_own_are_not():
    assert reply_facts.problems("We are open 9am to 6:30pm.") == []
    assert reply_facts.problems("We note your 2pm appointment.", "I am busy at 14:00") == []
    assert reply_facts.problems("Thank you, we have your note of 10.01.2027.") == []


def test_a_placeholder_is_caught_and_a_signature_one_replaced():
    draft = "Dear Sam,\n\nThank you.\n\nBest regards,\n[Your Name]"
    assert reply_facts.problems(draft) == ["placeholder"]
    assert reply_facts.tidy(draft).endswith("Best regards,\nProject West")
    assert reply_facts.problems(reply_facts.tidy(draft)) == []
