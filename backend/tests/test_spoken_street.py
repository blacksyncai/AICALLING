"""Agents say a property the way a person would: street name only, abbreviations as words."""
import pytest

from app.agent.runtime import opening_reads_wrong, render_vars, spoken_street, with_derived


@pytest.mark.parametrize("raw,said", [
    ("2246 Donnington NW Lane", "Donnington Lane"),
    ("9240 Walnut Hill NW Road #33", "Walnut Hill Road"),
    ("717 E 8th Street", "East 8th Street"),
    ("1025 N Sharon Amity Road", "North Sharon Amity Road"),
    ("123 Main St", "Main Street"),
    ("45 Oak Dr", "Oak Drive"),
    ("9 Elm Rd.", "Elm Road"),
    ("3 Pine Ct, Charlotte, NC", "Pine Court"),
    ("88 Park Ave Apt 4", "Park Avenue"),
    ("12 ST ANDREWS RD", "Saint Andrews Road"),
    ("14 Mt Holly Hwy", "Mount Holly Highway"),
    ("500 MAIN ST NW", "Main Street"),
    ("220 W 5TH ST", "West 5th Street"),
    ("77 Old Statesville Rd", "Old Statesville Road"),
    ("4132 Belle Meade Cir", "Belle Meade Circle"),
    ("19024 Wildcat Trl", "Wildcat Trail"),
])
def test_spoken_street(raw, said):
    assert spoken_street(raw) == said


def test_scripts_get_the_spoken_street_even_when_the_list_has_a_street_column():
    v = {"name": "Sai", "property_address": "2246 Donnington NW Lane", "property_street": "Donnington NW Lane"}
    assert render_vars("the property over on {{property_street}}", v) == "the property over on Donnington Lane"
    assert render_vars("{{property_street}}", {"property_address": "45 Oak Dr #2"}) == "Oak Drive"


def test_placeholder_names_are_dropped_so_the_agent_asks_for_the_owner():
    v = with_derived({"name": "No", "full_name": "No Name", "phone": "+17044553381"})
    assert "name" not in v and "full_name" not in v
    assert opening_reads_wrong("Hey, is this {{name}}?", {"name": "No", "full_name": "No Name"})
    assert not opening_reads_wrong("Hey, is this {{name}}?", {"name": "Sai", "full_name": "Sai Gali"})
