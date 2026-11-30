"""Login card: "Forgot password?" switches the same card to Reset password.

Both forms reuse the existing endpoints: sign in -> login, reset ->
password_reset (only csrf + email). A reset validation error comes back on
the card in reset mode; the standalone reset page is unchanged."""
import re

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

User = get_user_model()


def form_by_id(html, form_id):
    start = html.index(f'id="{form_id}"')
    start = html.rindex('<form', 0, start)
    return html[start:html.index('</form>', start)]


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class LoginResetModeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='staff-reset@example.test', password='Str0ng-pass-1',
                                             role='admin', email_verified=True)

    def test_login_page_has_both_forms_on_their_own_endpoints(self):
        html = self.client.get(reverse('login')).content.decode()
        self.assertIn('data-mode="signin"', html)
        signin = form_by_id(html, 'lgSigninForm')
        reset = form_by_id(html, 'lgResetForm')
        self.assertIn(f'action="{reverse("login")}"', signin)
        self.assertIn(f'action="{reverse("password_reset")}?from=login"', reset)
        # the reset form posts only what PasswordResetForm needs
        self.assertEqual(sorted(re.findall(r'name="([^"]+)"', reset)), ['csrfmiddlewaretoken', 'email'])
        self.assertEqual(sorted(re.findall(r'name="([^"]+)"', signin)), ['csrfmiddlewaretoken', 'password', 'username'])
        self.assertIn('Reset password', html)
        self.assertIn('Back to sign in', html)
        self.assertIn('id="lgBack"', html)
        self.assertIsNotNone(re.search(r'<button type="button" class="lg-linkbtn" id="lgBack"', html))  # never submits
        self.assertRegex(html, r'id="lgReset"[^>]*\binert\b')         # hidden mode is inert on load
        self.assertNotRegex(html, r'id="lgSignin"[^>]*\binert\b')

    def test_sign_in_still_works(self):
        r = self.client.post(reverse('login'), {'username': self.user.email, 'password': 'Str0ng-pass-1'})
        self.assertEqual(r.status_code, 302)
        r = self.client.post(reverse('login'), {'username': self.user.email, 'password': 'wrong'})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'data-mode="signin"')
        self.assertContains(r, 'Please enter a correct email address and password')

    def test_reset_from_card_uses_the_existing_flow(self):
        r = self.client.post(reverse('password_reset') + '?from=login', {'email': self.user.email})
        self.assertRedirects(r, reverse('password_reset_done'), fetch_redirect_response=False)
        from notifications.models import QueuedEmail
        self.assertTrue(QueuedEmail.objects.filter(recipient=self.user.email).exists() or
                        any(self.user.email in m.to for m in mail.outbox))

    def test_reset_error_reopens_the_card_in_reset_mode(self):
        r = self.client.post(reverse('password_reset') + '?from=login', {'email': 'not-an-email'})
        self.assertEqual(r.status_code, 200)
        self.assertTemplateUsed(r, 'registration/login.html')
        html = r.content.decode()
        self.assertIn('data-mode="reset"', html)
        self.assertIn('id="lgResetEmailError"', html)
        self.assertIn('value="not-an-email"', html)                    # what was typed is kept
        self.assertRegex(html, r'id="lgSignin"[^>]*\binert\b')
        self.assertIn(f'action="{reverse("login")}"', form_by_id(html, 'lgSigninForm'))  # sign in still posts to login

    def test_direct_reset_url_is_unchanged(self):
        r = self.client.get(reverse('password_reset'))
        self.assertTemplateUsed(r, 'registration/password_reset_form.html')
        r = self.client.post(reverse('password_reset'), {'email': 'not-an-email'})
        self.assertTemplateUsed(r, 'registration/password_reset_form.html')
        self.assertTemplateNotUsed(r, 'registration/login.html')


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_KICK_ON_QUEUE=False)
class ResetSentModalTests(TestCase):
    """The card sends the reset request in the background and shows
    "Check your email" as a modal; the Django email/token step is unchanged."""
    AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}

    def setUp(self):
        self.user = User.objects.create_user(email='modal-staff@example.test', password='Str0ng-pass-1',
                                             role='admin', email_verified=True)
        self.url = reverse('password_reset') + '?from=login'

    def queued_for(self, address):
        from notifications.models import QueuedEmail
        return (QueuedEmail.objects.filter(recipient=address).count()
                + sum(address in m.to for m in mail.outbox))

    def test_modal_copy_and_controls_are_on_the_page(self):
        html = self.client.get(reverse('login')).content.decode()
        dialog = html[html.index('<dialog class="lg-modal" id="lgResetSent"'):html.index('</dialog>')]
        self.assertIn('Check your email', dialog)
        self.assertIn('If an account exists for that email address, you&rsquo;ll receive a password reset link. '
                      'Check your inbox or spam folder.', dialog)
        self.assertIn('id="lgResetSentBack">Back to sign in</button>', dialog)
        self.assertNotRegex(html, r'<dialog[^>]*\bopen\b')                 # never open on load

    def test_registered_and_unregistered_get_the_same_answer_and_one_email(self):
        r1 = self.client.post(self.url, {'email': self.user.email}, **self.AJAX)
        r2 = self.client.post(self.url, {'email': 'nobody@example.test'}, **self.AJAX)
        self.assertEqual((r1.status_code, r1.json()), (200, {'ok': True}))
        self.assertEqual((r2.status_code, r2.json()), (200, {'ok': True}))
        self.assertEqual(self.queued_for(self.user.email), 1)              # the normal reset email, once
        self.assertEqual(self.queued_for('nobody@example.test'), 0)

    def test_reset_email_still_carries_a_working_token_link(self):
        self.client.post(self.url, {'email': self.user.email}, **self.AJAX)
        from notifications.models import QueuedEmail
        body = (QueuedEmail.objects.filter(recipient=self.user.email).values_list('text_body', flat=True).first()
                or mail.outbox[-1].body)
        link = re.search(r'/accounts/reset/[^/\s]+/[^/\s]+/', body).group(0)
        r = self.client.get(link, follow=True)
        self.assertContains(r, 'name="new_password1"')

    def test_validation_errors_stay_on_the_form(self):
        r = self.client.post(self.url, {'email': 'not-an-email'}, **self.AJAX)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {'ok': False, 'errors': {'email': ['Enter a valid email address.']}})
        r = self.client.post(self.url, {'email': ''}, **self.AJAX)
        self.assertEqual(r.json()['errors']['email'], ['This field is required.'])

    def test_csrf_is_still_required(self):
        from django.test import Client
        strict = Client(enforce_csrf_checks=True)
        self.assertEqual(strict.post(self.url, {'email': self.user.email}, **self.AJAX).status_code, 403)

    def test_done_page_is_still_the_fallback(self):
        r = self.client.post(self.url, {'email': self.user.email})          # no JavaScript
        self.assertRedirects(r, reverse('password_reset_done'))
        self.assertEqual(self.client.get(reverse('password_reset_done')).status_code, 200)
