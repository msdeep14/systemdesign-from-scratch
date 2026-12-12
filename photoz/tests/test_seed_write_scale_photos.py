from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from photos.models import Photo


class SeedWriteScalePhotosTests(TestCase):
    def test_seeds_requested_users_and_photos_idempotently(self):
        call_command("seed_write_scale_photos", users=3, photos=10, batch_size=4)
        self.assertEqual(User.objects.filter(username__startswith="write_seed_").count(), 3)
        seeded_photos = Photo.objects.filter(image__startswith="photos/seed/")
        self.assertEqual(seeded_photos.count(), 10)
        for photo in seeded_photos:
            self.assertTrue(photo.caption)
            self.assertNotIn("@", photo.caption)

        call_command("seed_write_scale_photos", users=3, photos=10, batch_size=4)
        self.assertEqual(Photo.objects.filter(image__startswith="photos/seed/").count(), 10)
