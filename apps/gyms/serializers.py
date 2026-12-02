from rest_framework import serializers

from .models import ClientGymLink, Gym
from .services import is_reserved_tin


class GymSerializer(serializers.ModelSerializer):
    is_main = serializers.BooleanField(required=False)
    tin = serializers.RegexField(r"^\d{10}$", error_messages={"invalid": "TIN must be exactly 10 digits."})

    class Meta:
        model = Gym
        fields = [
            "id", "name", "tin", "is_main", "auto_generated", "telebirr_number", "bank_name",
            "bank_account_name", "bank_account_number", "in_gym_system", "link_status", "remote_name",
            "last_checked_at", "last_error",
        ]
        read_only_fields = ["auto_generated", "in_gym_system", "link_status", "remote_name",
                            "last_checked_at", "last_error"]

    def validate_tin(self, value):
        trainer = self.context["request"].user
        qs = trainer.gyms.filter(tin=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("You already added a gym with this TIN.")
        keeps_own = self.instance and self.instance.auto_generated and self.instance.tin == value
        if is_reserved_tin(value) and not keeps_own:
            raise serializers.ValidationError("This TIN is reserved. Enter the gym's real TIN.")
        return value

    def validate_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("Enter the gym name.")
        return value.strip()


class ClientGymLinkSerializer(serializers.ModelSerializer):
    gym_id = serializers.IntegerField(read_only=True)
    gym_name = serializers.CharField(source="gym.name", read_only=True, default="")

    class Meta:
        model = ClientGymLink
        fields = ["gym_id", "gym_name", "machine_id", "sync_status", "message", "synced_at"]
