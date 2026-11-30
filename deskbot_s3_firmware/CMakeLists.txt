cmake_minimum_required(VERSION 3.16)

set(IDF_TARGET "esp32s3")
set(IDF_TARGET "esp32s3" CACHE STRING "IDF Build Target" FORCE)
set(ENV{IDF_TARGET} "esp32s3")

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(deskbot_s3)
