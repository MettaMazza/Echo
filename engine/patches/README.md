# Echo patches for llama.cpp b11429

Apply the patches in `series` order from a clean llama.cpp checkout at tag `b11429`. Set `echo_patches` to the absolute path of this directory.

```sh
while IFS= read -r file; do
    git apply --check "$echo_patches/$file" && git apply "$echo_patches/$file" || exit 1
done < "$echo_patches/series"
```

The patched CMake project includes the `test-prompt-disk` target. It exercises cache recovery, checkpoint retention, cache identity and cross-process sharing without loading a model.
