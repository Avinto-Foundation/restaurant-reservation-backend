from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.serializers import TokenRefreshSerializer

User = get_user_model()

EMAIL_TAKEN = 'A user with this email already exists.'


class UserSerializer(serializers.ModelSerializer):
    """The safe, public view of a user. It has no password field."""

    class Meta:
        model = User
        fields = ['id', 'email', 'full_name', 'phone', 'role']
        read_only_fields = fields


class RegisterSerializer(serializers.ModelSerializer):
    # Only these two roles are valid here, so "staff" and "admin" are rejected.
    role = serializers.ChoiceField(
        choices=[
            (User.Role.GUEST.value, User.Role.GUEST.label),
            (User.Role.MANAGER.value, User.Role.MANAGER.label),
        ],
        default=User.Role.GUEST.value,
    )
    password = serializers.CharField(write_only=True, max_length=128)

    class Meta:
        model = User
        fields = ['email', 'full_name', 'phone', 'role', 'password']
        # validate_email below replaces the default case-sensitive check.
        extra_kwargs = {'email': {'validators': []}}

    def validate_email(self, value):
        email = User.objects.normalize_email(value)
        if User.objects.filter(email=email).exists():
            raise serializers.ValidationError(EMAIL_TAKEN)
        return email

    def validate(self, attrs):
        # Give the validators the user's details, so a password that is
        # too similar to the email or name is rejected.
        user = User(email=attrs['email'], full_name=attrs['full_name'])
        try:
            validate_password(attrs['password'], user)
        except DjangoValidationError as error:
            raise serializers.ValidationError({'password': error.messages})
        return attrs

    def create(self, validated_data):
        try:
            with transaction.atomic():
                return User.objects.create_user(**validated_data)
        except IntegrityError:
            # Two requests with the same email arrived at the same moment.
            raise serializers.ValidationError({'email': [EMAIL_TAKEN]})

    def to_representation(self, user):
        return UserSerializer(user).data


class RefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        try:
            return super().validate(attrs)
        except User.DoesNotExist:
            # The user was deleted. Answer 401 instead of a server error.
            raise InvalidToken()
