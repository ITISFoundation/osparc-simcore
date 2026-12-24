from common_library.errors_classes import OsparcErrorMixin


class ClustersKeeperRuntimeError(OsparcErrorMixin, RuntimeError):
    msg_template: str = "clusters-keeper unexpected error"


class ConfigurationError(ClustersKeeperRuntimeError):
    msg_template: str = "Application misconfiguration: {msg}"


class EC2PrivateDNSNameNotAssignedError(ClustersKeeperRuntimeError):
    msg_template: str = "EC2 instance {instance_id} has no private DNS name assigned yet"
