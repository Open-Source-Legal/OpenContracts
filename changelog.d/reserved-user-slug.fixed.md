- **An account called `admin` could not be saved after its first save.**
  `users/models.py::User.save` gave it the slug `admin`, which is reserved, and
  then rejected that slug every time (`Slug is reserved and cannot be used.`):
  accepting the cookie notice or editing the profile failed. Generated slugs now
  skip reserved names (`shared/slug_utils.py::generate_unique_slug`), and an
  account that already has one keeps it and can be saved again.
