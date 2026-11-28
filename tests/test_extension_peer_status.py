import uuid
from inkcre_core.schemas.extension.main import ExtensionPeerStatus, SelectExtensionCommand


def test_shared_protocol_preserves_a_distribution_unknown_to_python():
  command = SelectExtensionCommand(
    action="select", extension="inkcre/capture", distribution="kotlin_apk", version="0.1.0"
  )
  status = ExtensionPeerStatus(
    peer_id=uuid.uuid4(), supported_distributions=(command.distribution,), extensions=()
  )
  assert status.supported_distributions == ("kotlin_apk",)
