import pytest

from scripts.check_core_package import check_default_dependencies


@pytest.mark.parametrize(
  "dependency",
  [
    "fastapi",
    "APScheduler[redis]>=3",
    'Starlette; extra == "app" or python_version >= "3"',
  ],
)
def test_default_install_rejects_service_dependencies(dependency: str) -> None:
  metadata = f"Requires-Dist: httpx\nRequires-Dist: {dependency}\n"
  with pytest.raises(ValueError, match="default SDK install"):
    check_default_dependencies(metadata.encode())


def test_service_extras_and_inactive_requirements_do_not_affect_sdk() -> None:
  check_default_dependencies(
    b'Requires-Dist: fastapi; extra == "app"\n'
    b'Requires-Dist: starlette; python_version < "2"\n'
    b"Requires-Dist: fastapi-tools\n"
  )
