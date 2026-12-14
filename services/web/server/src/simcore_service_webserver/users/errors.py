from typing import Any

from models_library.products import ProductName

from ..errors import WebServerBaseError


class UsersBaseError(WebServerBaseError): ...


class UserNotFoundError(UsersBaseError):
    def __init__(self, *, user_id: int | None = None, email: str | None = None, **ctx: Any):
        super().__init__(
            msg_template=("User id {user_id} not found" if user_id else f"User with email {email} not found"),
            **ctx,
        )
        self.user_id = user_id
        self.email = email


class UserNameDuplicateError(UsersBaseError):
    msg_template = "username is a unique ID and cannot create a new as '{user_name}' since it already exists "


class TokenNotFoundError(UsersBaseError):
    msg_template = "Token for service {service_id} not found"

    def __init__(self, *, service_id: str, **ctx: Any) -> None:
        super().__init__(**ctx)
        self.service_id = service_id


class UserDefaultWalletNotFoundError(UsersBaseError):
    msg_template = "Default wallet for user {uid} not found"

    def __init__(self, uid: int | None = None, **ctx: Any):
        super().__init__(**ctx)
        self.uid = uid


class AlreadyPreRegisteredError(UsersBaseError):
    msg_template = "User is already pre-registered. Found multiple matches for '{email}' in {product_name}"

    def __init__(self, *, email: str, product_name: ProductName, **ctx: Any) -> None:
        super().__init__(**ctx)
        self.email = email
        self.product_name = product_name


class BillingDetailsNotFoundError(UsersBaseError):
    # NOTE: this is for internal log and should not be transmitted to the final user
    msg_template = "Billing details are missing for user_id={user_id}. TIP: Check whether this user is pre-registered"


class MissingGroupExtraPropertiesForProductError(UsersBaseError):
    msg_template = "Missing group_extra_property for product_name={product_name}"
    tip = "Add a new row in group_extra_property table and assign it to this product"


class PendingPreRegistrationNotFoundError(UsersBaseError):
    msg_template = "No pending pre-registration found for email {email} in product {product_name}"

    def __init__(self, *, email: str, product_name: str, **ctx: Any):
        super().__init__(**ctx)
        self.email = email
        self.product_name = product_name


class PreRegistrationNotFoundError(UsersBaseError):
    msg_template = "Pre-registration with id {pre_registration_id} not found"

    def __init__(self, *, pre_registration_id: int, **ctx: Any):
        super().__init__(**ctx)
        self.pre_registration_id = pre_registration_id


class PreRegistrationAlreadyReviewedError(UsersBaseError):
    msg_template = "Pre-registration with id {pre_registration_id} is already reviewed with status {status}"

    def __init__(self, *, pre_registration_id: int, status: str, **ctx: Any):
        super().__init__(**ctx)
        self.pre_registration_id = pre_registration_id
        self.status = status


class PreRegistrationAlreadyLinkedToAccountError(UsersBaseError):
    msg_template = "Pre-registration with id {pre_registration_id} is already linked to user {user_id}"

    def __init__(self, *, pre_registration_id: int, user_id: int, **ctx: Any):
        super().__init__(**ctx)
        self.pre_registration_id = pre_registration_id
        self.user_id = user_id


class UserAccountNotActiveError(UsersBaseError):
    msg_template = "Cannot grant product access to user_id={user_id}: account status is {status} (expected ACTIVE)"

    def __init__(self, *, user_id: int, status: str, **ctx: Any):
        super().__init__(**ctx)
        self.user_id = user_id
        self.status = status


class InvitationUrlRequiredError(UsersBaseError):
    msg_template = "An invitation URL is required to approve email {email}: no existing account was found for it"

    def __init__(self, *, email: str, **ctx: Any):
        super().__init__(**ctx)
        self.email = email


class PreRegistrationDuplicateInProductError(UsersBaseError):
    msg_template = "A pre-registration with email {email} already exists in product {product_name}"

    def __init__(self, *, email: str, product_name: str, **ctx: Any):
        super().__init__(**ctx)
        self.email = email
        self.product_name = product_name


class PhoneRegistrationPendingNotFoundError(UsersBaseError):
    msg_template = "No pending phone registration found"


class PhoneRegistrationSessionInvalidError(UsersBaseError):
    msg_template = "Invalid phone registration session"


class PhoneRegistrationCodeInvalidError(UsersBaseError):
    msg_template = "Invalid confirmation code"
