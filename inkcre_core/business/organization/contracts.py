class OrganizationError(RuntimeError):
  """Base failure at the Organization capability boundary."""


class OrganizationBlockNotFoundError(OrganizationError):
  pass


class OrganizationNotConfiguredError(OrganizationError):
  pass


class OrganizationAgentNotFoundError(OrganizationError):
  pass


class OrganizationExecutionError(OrganizationError):
  pass


class OrganizationBudgetExceededError(OrganizationExecutionError):
  """One Agent Turn ended at its configured model-call limit."""


class OrganizationDelegationError(OrganizationError):
  pass


ORGANIZATION_ERRORS: dict[type[RuntimeError], tuple[int, str]] = {
  OrganizationBlockNotFoundError: (404, "block-not-found"),
  OrganizationNotConfiguredError: (409, "organization-not-configured"),
  OrganizationAgentNotFoundError: (409, "organization-agent-unavailable"),
}
