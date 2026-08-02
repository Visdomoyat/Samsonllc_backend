from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordChangeForm

User = get_user_model()


class UsernameChangeForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ('username',)

    def clean_username(self):
        username = self.cleaned_data['username'].strip()
        if (
            User.objects.exclude(pk=self.instance.pk)
            .filter(username__iexact=username)
            .exists()
        ):
            raise forms.ValidationError('That username is already taken.')
        return username


class AccountPasswordChangeForm(PasswordChangeForm):
    """Password change form used by the admin account API."""
