cmake_minimum_required(VERSION 3.24)
project(FlyCamSplashTests LANGUAGES CXX)

find_package(Qt6 REQUIRED COMPONENTS Core Gui Test)
qt_standard_project_setup()

qt_add_executable(FlyCamSplashScreenTest
    FlyCamSplashScreenTest.cc
    ../src/FlyCamSplashScreen.cc
    ../src/FlyCamSplashScreen.h
)
target_compile_features(FlyCamSplashScreenTest PRIVATE cxx_std_17)
target_include_directories(FlyCamSplashScreenTest PRIVATE ../src)
target_link_libraries(FlyCamSplashScreenTest PRIVATE Qt6::Core Qt6::Gui Qt6::Test)
qt_add_resources(FlyCamSplashScreenTest "branding"
    PREFIX "/flycam/branding"
    BASE "../res/Images"
    FILES "../res/Images/flycam_logo.png"
)

enable_testing()
add_test(NAME FlyCamSplashScreenTest COMMAND FlyCamSplashScreenTest)
set_tests_properties(FlyCamSplashScreenTest PROPERTIES TIMEOUT 45 LABELS "Unit")
