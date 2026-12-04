# Sourced by run.sh and conformance.sh: image_for KEY prints the image that
# compose.images.yaml pins for service KEY (tag@digest), or fails naming KEY.
# Assign it to a variable (IMAGE="$(image_for KEY)") rather than using it
# inline in a command's arguments, where set -e would not stop on its failure.
_images_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$_images_dir/../service_image.sh"

image_for() {
  service_image "$_images_dir/compose.images.yaml" "$1"
}
