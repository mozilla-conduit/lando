import enum
import json
import logging

from django.db import ProgrammingError, models
from django.utils.translation import gettext_lazy

from lando.main.models.base import BaseModel

logger = logging.getLogger(__name__)

ConfigurationValueType = bool | dict | int | str


@enum.unique
class ConfigurationKey(enum.Enum):
    """Configuration keys used throughout the system."""

    API_IN_MAINTENANCE = "API_IN_MAINTENANCE"
    GITHUB_CHECKS_SKIPLIST = "GITHUB_CHECKS_SKIPLIST"  # STR, comma separated
    GITHUB_REVIEWERS_MAP = "GITHUB_REVIEWERS_MAP"
    MAINTENANCE_MESSAGE = "MAINTENANCE_MESSAGE"
    MAX_JOB_ATTEMPTS = "MAX_JOB_ATTEMPTS"
    PROFILING_ENABLED = "PROFILING_ENABLED"
    REVERT_ALLOWED_REPOS = "REVERT_ALLOWED_REPOS"
    REVERT_MAX_AGE_HOURS = "REVERT_MAX_AGE_HOURS"
    UPLIFT_HACKBOT_ENABLED = "UPLIFT_HACKBOT_ENABLED"
    UPLIFT_TRY_ENABLED = "UPLIFT_TRY_ENABLED"
    WORKER_QUEUE_SIZE_ALERT_THRESHOLD = "WORKER_QUEUE_SIZE_ALERT_THRESHOLD"


class VariableTypeChoices(models.TextChoices):
    """Types that will be used to determine what to parse string values into."""

    BOOL = "BOOL", gettext_lazy("Boolean")
    INT = "INT", gettext_lazy("Integer")
    JSON = "JSON", gettext_lazy("JSON object")
    STR = "STR", gettext_lazy("String")


class ConfigurationVariable(BaseModel):
    """An arbitrary key-value table store that can be used to configure the system."""

    key = models.TextField(unique=True)
    raw_value = models.TextField(default="", blank=True)

    variable_type = models.CharField(
        max_length=4,
        choices=VariableTypeChoices,
        default=VariableTypeChoices.STR,
        null=True,  # TODO: should change this to not-nullable
        blank=True,
    )

    def __str__(self) -> str:
        return self.key

    @property
    def value(self) -> ConfigurationValueType:
        """The parsed value of `raw_value` based on `variable_type`.

        Returns:
            If `variable_type` is set to `VariableTypeChoices.BOOL`, then `raw_value` is
            checked against a list of "truthy" values and a boolean is returned. If it
            is set to `VariableTypeChoices.INT`, then `raw_value` is converted to an integer
            before being returned. Otherwise, if it is set to `VariableTypeChoices.STR`,
            `raw_value` is returned as the original string.

        Raises:
            `ValueError`: If `variable_type` is set to `INT`, but `raw_value` is not a
            string representing an integer.
        """
        if self.variable_type == VariableTypeChoices.BOOL:
            return self.raw_value.lower() in ("1", "true")
        elif self.variable_type == VariableTypeChoices.INT:
            try:
                return int(self.raw_value)
            except ValueError:
                logger.error(f"Could not convert {self.raw_value} to an integer.")
        elif self.variable_type == VariableTypeChoices.JSON:
            try:
                return json.loads(self.raw_value)
            except ValueError:
                logger.error(f"Could not convert {self.raw_value} to a JSON object.")
        elif self.variable_type == VariableTypeChoices.STR:
            return self.raw_value

        raise ValueError("Could not parse raw value for configuration variable.")

    @classmethod
    def get(
        cls, key: ConfigurationKey, default: ConfigurationValueType
    ) -> ConfigurationValueType:
        """Fetch a variable using `key`, return `default` if it does not exist.

        Returns: The parsed value of the configuration variable, of type `str`, `int`,
            `bool`, or `dict`.
        """
        try:
            return cls.objects.get(key=key.value).value
        except cls.DoesNotExist:
            return default

    @classmethod
    def set(
        cls,
        key: ConfigurationKey | str,
        variable_type: VariableTypeChoices,
        raw_value: ConfigurationValueType,
    ) -> ConfigurationValueType | None:
        """Set a variable `key` of type `variable_type` and value `raw_value`.

        Returns:
            ConfigurationVariable: The configuration variable that was created and/or
                set.

        NOTE: This method will create the variable with the provided `key` if it does
        not exist.
        """
        key_value = key if isinstance(key, str) else key.value
        try:
            record = cls.objects.get(key=key_value)
        except cls.DoesNotExist:
            record = None
        if (
            record
            and record.variable_type == variable_type
            and record.raw_value == raw_value
        ):
            logger.info(
                f"Configuration variable {key_value} is already set to {raw_value}."
            )
            return

        if not record:
            logger.info(f"Creating new configuration variable {key_value}.")
            record = cls()

        if record.raw_value:
            logger.info(
                f"Configuration variable {key_value} previously set to {record.raw_value} "
            )
        record.variable_type = variable_type
        record.key = key_value
        record.raw_value = raw_value

        if record.variable_type == VariableTypeChoices.JSON:
            record.raw_value = json.dumps(json.loads(record.raw_value))

        logger.info(
            f"Configuration variable {key_value} set to {raw_value} ({record.value})"
        )

        if not record.pk:
            # Record does not exist in DB and must be saved using `.save`.
            record.save()
        else:
            # Record with this key already exists in the database. Try to save
            # first.
            try:
                record.save()
            except ProgrammingError as e:
                # In some cases, saving the variable may not work (e.g., if there are
                # pending migrations when running the maintenance command.) Try
                # updating the variable object instead, as a last resort.
                ConfigurationVariable.objects.filter(pk=record.pk).update(
                    variable_type=variable_type,
                    key=key.value,
                    raw_value=raw_value,
                )
                logger.error(e)
                logger.warning(f"{record} was changed using an update instead of save")

        return record
