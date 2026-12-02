from contextlib import suppress

from aiohttp import web
from common_library.users_enums import UserRole
from models_library.emails import LowerCaseEmailStr
from models_library.groups import (
    AccessRightsDict,
    Group,
    GroupID,
    GroupMember,
    GroupsByTypeTuple,
    GroupType,
    StandardGroupCreate,
    StandardGroupUpdate,
)
from models_library.products import ProductName
from models_library.users import UserID, UserNameID
from pydantic import EmailStr

from ..products import products_service
from ..products.models import Product
from ..users import users_service
from . import _groups_repository
from .exceptions import GroupNotFoundError, GroupsError, UserInsufficientRightsError

#
# GROUPS
#


async def get_group_by_gid(app: web.Application, group_id: GroupID) -> Group | None:
    group_db = await _groups_repository.get_group_by_gid(app, group_id=group_id)

    if group_db:
        return Group.model_construct(**group_db.model_dump())
    return None


def _check_requested_rights_are_subset(
    *,
    user_id: UserID,
    group_id: GroupID,
    allowed_rights: AccessRightsDict,
    requested_rights: AccessRightsDict,
) -> None:
    for permission in ("read", "write", "delete"):
        if requested_rights[permission] and not allowed_rights[permission]:
            raise UserInsufficientRightsError(user_id=user_id, gid=group_id, permission=permission)


async def check_group_sharing_allowed(
    app: web.Application,
    *,
    user_id: UserID,
    group_id: GroupID,
    product_name: ProductName,
    allowed_rights: AccessRightsDict,
    requested_rights: AccessRightsDict,
    resource_is_template: bool = False,
) -> None:
    """Validates that ``user_id`` — holding ``allowed_rights`` on a resource — may grant
    ``requested_rights`` on that resource to ``group_id``.

    Group-type rules mirror the client's collaborators manager:
    - the platform Everyone group is never shareable
    - a product Everyone group only on TEMPLATE resources by TESTER+ callers of that same
      product (server-side twin of the client's `study.everyone.share` gate); a group of
      another product is never shareable
    - the product support group is always shareable
    - other STANDARD groups (organizations) require caller membership
    - PRIMARY groups (individual users) are always shareable

    Grants must also be a subset of the caller's own rights, so a collaborator can never
    widen what they hand out (including their own row).

    Raises:
        GroupNotFoundError: if the group does not exist or the caller is not a member of
            the target organization
        UserInsufficientRightsError: if the group type/role gate or the rights-subset
            check fails
    """
    group: Group | None = await get_group_by_gid(app, group_id)
    if group is None:
        raise GroupNotFoundError(gid=group_id)

    product = products_service.get_product(app, product_name=product_name)
    # a product's Everyone group has type STANDARD, so it is told apart from an
    # organization only by its membership in this set
    product_group_ids: set[GroupID] = {
        p.group_id for p in products_service.list_products(app) if p.group_id is not None
    }

    if group.group_type == GroupType.EVERYONE:
        raise UserInsufficientRightsError(user_id=user_id, gid=group_id, permission="write")

    if group_id in product_group_ids:
        if group_id != product.group_id:
            raise UserInsufficientRightsError(user_id=user_id, gid=group_id, permission="write")

        # current product's Everyone group
        user_role = await users_service.get_user_role(app, user_id=user_id)
        if not resource_is_template or user_role < UserRole.TESTER:
            raise UserInsufficientRightsError(user_id=user_id, gid=group_id, permission="write")

    elif group.group_type == GroupType.STANDARD and (
        product.support_standard_group_id is None or group_id != product.support_standard_group_id
    ):
        # organization: only members may share resources with it
        await _groups_repository.get_any_group_for_user(app, user_id=user_id, group_gid=group_id)

    _check_requested_rights_are_subset(
        user_id=user_id,
        group_id=group_id,
        allowed_rights=allowed_rights,
        requested_rights=requested_rights,
    )


#
# USER GROUPS: groups a user belongs to
#


async def list_user_groups_with_read_access(
    app: web.Application,
    *,
    user_id: UserID,
    product_name: ProductName | None = None,
) -> GroupsByTypeTuple:
    """
    Returns the user primary group, standard groups and the all group.

    When product_name is provided, standard groups that are system groups
    (group_id or support_standard_group_id) of a different product are excluded.
    """
    # NOTE: Careful! It seems we are filtering out groups, such as Product Groups,
    # because they do not have read access. I believe this was done because the
    # frontend did not want to display them.
    return await _groups_repository.get_all_user_groups_with_read_access(
        app, user_id=user_id, product_name=product_name
    )


async def list_user_groups_ids_with_read_access(app: web.Application, *, user_id: UserID) -> list[GroupID]:
    return await _groups_repository.get_ids_of_all_user_groups_with_read_access(app, user_id=user_id)


async def list_all_user_groups_ids(app: web.Application, *, user_id: UserID) -> list[GroupID]:
    return await _groups_repository.get_ids_of_all_user_groups(app, user_id=user_id)


async def get_all_user_groups_ids_and_primary_gid(
    app: web.Application, *, user_id: UserID
) -> tuple[list[GroupID], GroupID]:
    """Returns (all_group_ids, primary_group_id) in a single DB round-trip.

    Use instead of calling list_all_user_groups_ids + get_user_primary_group_id separately.
    """
    return await _groups_repository.get_ids_of_all_user_groups_and_primary_gid(app, user_id=user_id)


async def get_product_group_for_user(
    app: web.Application, *, user_id: UserID, product_gid: GroupID
) -> tuple[Group, AccessRightsDict]:
    """
    Returns product's group if user belongs to it, otherwise it
    raises GroupNotFoundError
    """
    return await _groups_repository.get_any_group_for_user(app, user_id=user_id, group_gid=product_gid)


async def get_user_profile_groups(
    app: web.Application, *, user_id: UserID, product: Product
) -> tuple[
    GroupsByTypeTuple,
    tuple[Group, AccessRightsDict] | None,
    Group | None,
    Group | None,
]:
    """
    Get all groups needed for user profile including standard groups,
    product group, and support group.

    Returns:
        Tuple of (groups_by_type, my_product_group, product_support_group)
    """
    groups_by_type = await list_user_groups_with_read_access(app, user_id=user_id, product_name=product.name)

    my_product_group = None
    if product.group_id:  # Product group is optional
        with suppress(GroupNotFoundError):
            my_product_group = await get_product_group_for_user(
                app=app,
                user_id=user_id,
                product_gid=product.group_id,
            )

    product_support_group = None
    if product.support_standard_group_id:  # Support group is optional
        # NOTE: my_support_group can be part of groups_by_type.standard!
        product_support_group = await get_group_by_gid(app, product.support_standard_group_id)

    product_chatbot_primary_group = None
    if product.support_chatbot_user_id:
        group_id = await users_service.get_user_primary_group_id(app, user_id=product.support_chatbot_user_id)
        product_chatbot_primary_group = await get_group_by_gid(app, group_id)

    return (
        groups_by_type,
        my_product_group,
        product_support_group,
        product_chatbot_primary_group,
    )


#
# CRUD operations on groups linked to a user
#


async def create_standard_group(
    app: web.Application,
    *,
    user_id: UserID,
    create: StandardGroupCreate,
) -> tuple[Group, AccessRightsDict]:
    """NOTE: creation/update and deletion restricted to STANDARD groups

    raises GroupNotFoundError
    raises UserInsufficientRightsError: needs WRITE access
    """
    return await _groups_repository.create_standard_group(
        app,
        user_id=user_id,
        create=create,
    )


async def get_associated_group(
    app: web.Application,
    *,
    user_id: UserID,
    group_id: GroupID,
) -> tuple[Group, AccessRightsDict]:
    """NOTE: here it can also be a non-standard group

    raises GroupNotFoundError
    raises UserInsufficientRightsError: needs READ access
    """
    return await _groups_repository.get_user_group(app, user_id=user_id, group_id=group_id)


async def update_standard_group(
    app: web.Application,
    *,
    user_id: UserID,
    group_id: GroupID,
    update: StandardGroupUpdate,
) -> tuple[Group, AccessRightsDict]:
    """NOTE: creation/update and deletion restricted to STANDARD groups

    raises GroupNotFoundError
    raises UserInsufficientRightsError: needs WRITE access
    """

    return await _groups_repository.update_standard_group(
        app,
        user_id=user_id,
        group_id=group_id,
        update=update,
    )


async def delete_standard_group(app: web.Application, *, user_id: UserID, group_id: GroupID) -> None:
    """NOTE: creation/update and deletion restricted to STANDARD groups

    raises GroupNotFoundError
    raises UserInsufficientRightsError: needs DELETE access
    """
    return await _groups_repository.delete_standard_group(app, user_id=user_id, group_id=group_id)


#
# GROUP MEMBERS (= a user with some access-rights to a group)
#


async def list_group_members_with_caller_check(
    app: web.Application, user_id: UserID, group_id: GroupID
) -> list[GroupMember]:
    return await _groups_repository.list_users_in_group_with_caller_check(
        app, caller_user_id=user_id, group_id=group_id
    )


async def list_group_members(app: web.Application, group_id: GroupID) -> list[GroupMember]:
    return await _groups_repository.list_users_in_group(app, group_id=group_id)


async def get_group_member(
    app: web.Application,
    user_id: UserID,
    group_id: GroupID,
    the_user_id_in_group: UserID,
) -> GroupMember:
    return await _groups_repository.get_user_in_group(
        app,
        caller_id=user_id,
        group_id=group_id,
        the_user_id_in_group=the_user_id_in_group,
    )


async def update_group_member(
    app: web.Application,
    user_id: UserID,
    group_id: GroupID,
    the_user_id_in_group: UserID,
    access_rights: AccessRightsDict,
) -> GroupMember:
    return await _groups_repository.update_user_in_group(
        app,
        caller_id=user_id,
        group_id=group_id,
        the_user_id_in_group=the_user_id_in_group,
        access_rights=access_rights,
    )


async def delete_group_member(
    app: web.Application,
    user_id: UserID,
    group_id: GroupID,
    the_user_id_in_group: UserID,
) -> None:
    return await _groups_repository.delete_user_from_group(
        app,
        caller_id=user_id,
        group_id=group_id,
        the_user_id_in_group=the_user_id_in_group,
    )


async def is_user_by_email_in_group(app: web.Application, user_email: LowerCaseEmailStr, group_id: GroupID) -> bool:
    return await _groups_repository.is_user_by_email_in_group(
        app,
        email=user_email,
        group_id=group_id,
    )


async def is_user_in_group(app: web.Application, *, user_id: UserID, group_id: GroupID) -> bool:
    return await _groups_repository.is_user_in_group(app, user_id=user_id, group_id=group_id)


async def auto_add_user_to_groups(app: web.Application, user_id: UserID) -> None:
    user: dict = await users_service.get_user(app, user_id)
    return await _groups_repository.auto_add_user_to_groups(app, user=user)


async def auto_add_user_to_product_group(
    app: web.Application,
    user_id: UserID,
    product_name: ProductName,
) -> GroupID:
    return await _groups_repository.auto_add_user_to_product_group(app, user_id=user_id, product_name=product_name)


def _only_one_true(*args):
    return sum(bool(arg) for arg in args) == 1


async def add_user_in_group(
    app: web.Application,
    user_id: UserID,
    group_id: GroupID,
    *,
    # identifies
    new_by_user_id: UserID | None = None,
    new_by_user_name: UserNameID | None = None,
    new_by_user_email: EmailStr | None = None,
    access_rights: AccessRightsDict | None = None,
) -> None:
    """Adds new_user (either by id or email) in group (with gid) owned by user_id

    Raises:
        UserInGroupNotFoundError
        GroupsException
        GroupNotFoundError
        UserInsufficientRightsError
    """
    if not _only_one_true(new_by_user_id, new_by_user_name, new_by_user_email):
        msg = "Invalid method call, required one of these: user id, username or user email, none provided"
        raise GroupsError(msg=msg)

    # First check if caller has write access to the group
    await _groups_repository.check_group_write_access(app, caller_id=user_id, group_id=group_id)

    # get target user to add to group
    if new_by_user_email:
        user = await _groups_repository.get_user_from_email(app, email=new_by_user_email, caller_id=user_id)
        new_by_user_id = user.id

    if new_by_user_id is not None:
        new_user = await users_service.get_user(app, new_by_user_id)
        new_by_user_name = new_user["name"]

    return await _groups_repository.add_new_user_in_group(
        app,
        group_id=group_id,
        new_user_id=new_by_user_id,
        new_user_name=new_by_user_name,
        access_rights=access_rights,
    )
