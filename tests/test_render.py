import pytest
import yaml

from scripts.lib.context import ConfigurationError
from scripts.render import render_manifest


def test_unresolved_placeholder_fails():
    with pytest.raises(ConfigurationError, match="IMAGE"):
        render_manifest("image: ${IMAGE}", {})


def test_render_preserves_scalar_types():
    rendered = render_manifest(
        "spec:\n  suspend: true\n  replicas: 4\n  env:\n    value: ${VALUE}\n",
        {"VALUE": "false"},
    )
    spec = yaml.safe_load(rendered)["spec"]
    assert spec["suspend"] is True
    assert spec["replicas"] == 4
    assert spec["env"]["value"] == "false"


def test_multiline_value_cannot_inject_yaml_fields():
    rendered = render_manifest("metadata:\n  name: ${NAME}\n", {"NAME": "x\nprivileged: true"})
    assert yaml.safe_load(rendered) == {"metadata": {"name": "x\nprivileged: true"}}


def test_multi_document_rendering():
    result = render_manifest("name: ${NAME}\n---\nname: ${NAME}-second\n", {"NAME": "job"})
    assert list(yaml.safe_load_all(result)) == [{"name": "job"}, {"name": "job-second"}]


def test_whole_placeholder_with_int_value_renders_an_int():
    rendered = render_manifest("replicas: ${WORKERS}\nentrypoint: run --workers ${WORKERS}\n", {"WORKERS": 2})
    assert yaml.safe_load(rendered) == {"replicas": 2, "entrypoint": "run --workers 2"}


@pytest.mark.parametrize("value", [True, 1.5, None, ["2"]])
def test_render_rejects_values_that_are_not_strings_or_ints(value):
    with pytest.raises(ConfigurationError, match="strings or integers"):
        render_manifest("replicas: ${WORKERS}\n", {"WORKERS": value})
