from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse


User = get_user_model()
WAREHOUSE_ADMIN = "Администратор"
SELLER = "Заведующий складом"
STOREKEEPER = "Кладовщик"
INITIAL_PASSWORD = "Test-branch!74-Delta"
UPDATED_PASSWORD = "Test-map!93-Quartz"


class AccountAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_role = Group.objects.create(name=WAREHOUSE_ADMIN)
        cls.seller_role = Group.objects.create(name=SELLER)
        cls.warehouse_admin = User.objects.create_user(username="warehouse-admin")
        cls.warehouse_admin.groups.add(cls.admin_role)
        cls.seller = User.objects.create_user(username="warehouse-seller", password=INITIAL_PASSWORD)
        cls.seller.groups.add(cls.seller_role)
        cls.staff = User.objects.create_user(username="system-staff", is_staff=True)
        cls.superuser = User.objects.create_superuser(username="site-owner")

    def creation_data(self, **overrides):
        return {
            "username": "warehouse-new-user",
            "first_name": "Анна",
            "last_name": "Иванова",
            "email": "new-warehouse-user@example.test",
            "roles": [STOREKEEPER],
            "password1": INITIAL_PASSWORD,
            "password2": INITIAL_PASSWORD,
        } | overrides

    def edit_url(self, user):
        return reverse("user_edit", kwargs={"pk": user.pk})

    def password_data(self):
        return {
            "action": "password",
            "new_password1": UPDATED_PASSWORD,
            "new_password2": UPDATED_PASSWORD,
        }

    def test_warehouse_admin_creates_user_with_hashed_password_and_warehouse_role(self):
        self.client.force_login(self.warehouse_admin)
        create_url = reverse("user_create")
        self.assertEqual(self.client.get(create_url).status_code, 200)
        response = self.client.post(create_url, self.creation_data(is_staff="on", is_superuser="on"))
        self.assertEqual(response.status_code, 302)

        created = User.objects.get(username="warehouse-new-user")
        self.assertEqual(created.first_name, "Анна")
        self.assertEqual(created.email, "new-warehouse-user@example.test")
        self.assertEqual(set(created.groups.values_list("name", flat=True)), {STOREKEEPER})
        self.assertFalse(created.is_staff)
        self.assertFalse(created.is_superuser)
        self.assertNotEqual(created.password, INITIAL_PASSWORD)
        self.assertTrue(created.check_password(INITIAL_PASSWORD))
        self.assertContains(self.client.get(reverse("user_list")), created.username)
        self.assertNotContains(self.client.get(self.edit_url(created)), created.password)
        self.assertTrue(self.client.login(username=created.username, password=INITIAL_PASSWORD))

    def test_non_admin_cannot_manage_users(self):
        self.client.force_login(self.seller)
        self.assertEqual(self.client.get(reverse("user_list")).status_code, 403)
        self.assertEqual(self.client.post(reverse("user_create"), self.creation_data()).status_code, 403)
        self.assertEqual(self.client.post(self.edit_url(self.warehouse_admin), self.password_data()).status_code, 403)
        self.assertFalse(User.objects.filter(username="warehouse-new-user").exists())

    def test_warehouse_admin_cannot_reset_system_account_passwords(self):
        self.client.force_login(self.warehouse_admin)
        for account in (self.staff, self.superuser):
            with self.subTest(username=account.username):
                before = account.password
                url = self.edit_url(account)
                self.assertIn(self.client.get(url).status_code, (403, 404))
                self.assertIn(self.client.post(url, self.password_data()).status_code, (403, 404))
                account.refresh_from_db()
                self.assertEqual(account.password, before)

    def test_warehouse_admin_edits_username_and_resets_password(self):
        other_group = Group.objects.create(name="Сторонняя группа")
        self.seller.groups.add(other_group)
        self.client.force_login(self.warehouse_admin)
        url = self.edit_url(self.seller)
        response = self.client.post(url, {
            "action": "details",
            "username": "warehouse-clerk",
            "first_name": "Мария",
            "last_name": "",
            "email": "warehouse-clerk@example.test",
            "roles": [STOREKEEPER],
        })
        self.assertEqual(response.status_code, 302)
        self.seller.refresh_from_db()
        self.assertEqual(self.seller.username, "warehouse-clerk")
        self.assertEqual(self.seller.email, "warehouse-clerk@example.test")
        self.assertEqual(set(self.seller.groups.values_list("name", flat=True)), {STOREKEEPER, other_group.name})
        self.assertTrue(self.seller.check_password(INITIAL_PASSWORD))

        self.assertEqual(self.client.post(url, self.password_data()).status_code, 302)
        self.seller.refresh_from_db()
        self.assertFalse(self.seller.check_password(INITIAL_PASSWORD))
        self.assertTrue(self.client.login(username=self.seller.username, password=UPDATED_PASSWORD))

    def test_superuser_can_reset_staff_password(self):
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.post(self.edit_url(self.staff), self.password_data()).status_code, 302)
        self.staff.refresh_from_db()
        self.assertTrue(self.staff.check_password(UPDATED_PASSWORD))
        self.assertTrue(self.staff.is_staff)

    def test_warehouse_admin_can_rename_own_account_without_losing_its_role(self):
        self.client.force_login(self.warehouse_admin)
        url = self.edit_url(self.warehouse_admin)
        response = self.client.post(url, {
            "action": "details", "username": "renamed-admin", "roles": [SELLER],
        })
        self.assertEqual(response.status_code, 302)
        self.warehouse_admin.refresh_from_db()
        self.assertEqual(self.warehouse_admin.username, "renamed-admin")
        self.assertEqual(set(self.warehouse_admin.groups.values_list("name", flat=True)), {WAREHOUSE_ADMIN})
        self.assertEqual(self.client.post(url, self.password_data()).status_code, 403)
        self.assertEqual(self.client.get(reverse("user_list")).status_code, 200)
