from common_library.errors_classes import OsparcErrorMixin
from models_library.resource_tracker_licensed_items_purchases import (
    LicensedItemPurchaseID,
)


class ResourceUsageTrackerBaseError(OsparcErrorMixin, Exception):
    msg_template = "Resource usage Tracker Service Error"


class ConfigurationError(ResourceUsageTrackerBaseError): ...


###  NotCreatedDBError


class NotCreatedDBError(ResourceUsageTrackerBaseError):
    msg_template = "Data was not inserted to the DB. Data: {data}"


class ServiceRunNotCreatedDBError(NotCreatedDBError): ...


class CreditTransactionNotCreatedDBError(NotCreatedDBError): ...


class PricingPlanNotCreatedDBError(NotCreatedDBError): ...


class PricingUnitNotCreatedDBError(NotCreatedDBError): ...


class PricingUnitCostNotCreatedDBError(NotCreatedDBError): ...


class PricingPlanToServiceNotCreatedDBError(NotCreatedDBError): ...


### DoesNotExistsDBError


class PricingPlanDoesNotExistsDBError(ResourceUsageTrackerBaseError):
    msg_template = "Pricing plan {pricing_plan_id} does not exists"


class PricingUnitCostDoesNotExistsDBError(ResourceUsageTrackerBaseError):
    msg_template = "Pricing unit cost id {pricing_unit_cost_id} does not exists"


### NotFoundError


class RutNotFoundError(ResourceUsageTrackerBaseError): ...


class PricingPlanAndPricingUnitCombinationDoesNotExistsDBError(RutNotFoundError):
    """Unknown pricing plan/pricing unit combination in the product.

    Answered as 404 (and not 500) so that a client can tell an unknown pricing link apart from a
    failing resource usage tracker.
    """

    msg_template = (
        "Pricing plan {pricing_plan_id} and pricing unit {pricing_unit_id} does not exists in product {product_name}"
    )


class PricingPlanNotFoundForServiceError(RutNotFoundError):
    msg_template = "Pricing plan not found for service key {service_key} version {service_version}"


class LicensedItemPurchaseNotFoundError(RutNotFoundError):
    licensed_item_purchase_id: LicensedItemPurchaseID
