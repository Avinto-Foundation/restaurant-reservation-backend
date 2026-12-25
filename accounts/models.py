from django.contrib.auth.models import (
    AbstractBaseUser,
    BaseUserManager,
    PermissionsMixin,
)
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone


class UserManager(BaseUserManager):
    """Creates users with an email instead of a username."""

    @classmethod
    def normalize_email(cls, email):
        """Lowercase the whole email, so letter case never matters."""
        return (email or '').strip().lower()

    def get_by_natural_key(self, email):
        # Django calls this at login, so any letter case can log in.
        return super().get_by_natural_key(self.normalize_email(email))

    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError('An email address is required.')
        user = self.model(email=email, **extra_fields)
        user.set_password(password)  # Stores a hash, never the real password.
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields['is_staff'] = True
        extra_fields['is_superuser'] = True
        return self.create_user(email, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    class Role(models.TextChoices):
        GUEST = 'guest', 'Guest'
        MANAGER = 'manager', 'Manager'
        STAFF = 'staff', 'Staff'

    email = models.EmailField(
        unique=True,
        error_messages={'unique': 'A user with this email already exists.'},
    )
    full_name = models.CharField(max_length=150)
    phone = models.CharField(
        max_length=20,
        blank=True,
        validators=[
            RegexValidator(
                r'^\+?[0-9][0-9 -]{5,18}$',
                'Enter a valid phone number, for example +977 9812345678.',
            )
        ],
    )
    role = models.CharField(
        max_length=10, choices=Role.choices, default=Role.GUEST
    )
    is_active = models.BooleanField(
        default=True,
        help_text='Turn this off to block login instead of deleting the user.',
    )
    # Django's own flag. It is not the same thing as the "staff" role.
    is_staff = models.BooleanField(
        'admin site access',
        default=False,
        help_text='Can open the Django admin site. Not the restaurant "staff" role.',
    )
    date_joined = models.DateTimeField(default=timezone.now, editable=False)

    objects = UserManager()

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['full_name']  # Extra question asked by createsuperuser.

    class Meta:
        constraints = [
            # Even code that skips save() cannot store an uppercase email.
            # Together with unique=True, this makes emails case-insensitive.
            models.CheckConstraint(
                condition=models.Q(email=Lower('email')),
                name='user_email_is_lowercase',
            ),
        ]

    def __str__(self):
        return self.email

    def clean(self):
        # Forms call this before checking that the email is unique.
        super().clean()
        self.email = User.objects.normalize_email(self.email)
        self.check_role_matches_membership()

    def save(self, *args, **kwargs):
        self.email = User.objects.normalize_email(self.email)
        update_fields = kwargs.get('update_fields')
        if update_fields is None or 'role' in update_fields:
            self.check_role_matches_membership()
        super().save(*args, **kwargs)

    def check_role_matches_membership(self):
        """Refuse a new role if the user's restaurant membership has another."""
        mismatch = (
            User.objects.filter(pk=self.pk, membership__isnull=False)
            .exclude(membership__role=self.role)
            .exists()
        )
        if mismatch:
            raise ValidationError(
                {'role': 'This user has a restaurant membership with another role.'}
            )
