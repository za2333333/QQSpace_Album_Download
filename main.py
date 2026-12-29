# -*- coding: UTF-8 -*-
import asyncio
import json
import os
import re
import shutil
import time
import traceback
from threading import Thread, Event
from PySide6.QtCore import QObject, Signal
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from bs4 import BeautifulSoup
import aiohttp
import aiofiles
import mkdir
# 导入sys
import sys
# 任何一个PySide界面程序都需要使用QApplication
# 我们要展示一个普通的窗口，所以需要导入QWidget，用来让我们自己的类继承
from PySide6.QtWidgets import QApplication, QWidget, QFileDialog, QTabWidget, QMessageBox, QTextBrowser,QPushButton
# 导入我们生成的界面
from UI1 import Ui_Form
from log_print import *
from log_print import Logger    # 显式导入（C5）：不再依赖 import * 的隐式带出

# 下载失败后的最大自动重试轮数（第六单用户拍板 3 轮改 1 轮）：
# 轮数用完仍失败的照片记入失败清单并写入日志，之后整个运行只问询一次是否重下；
# 答「是」即自动滚轮重下直到全部救回、不再逐轮询问，答「否」停手保留清单
MAX_RETRY_ROUND = 1

# 第四步进度显示的刷新间隔：每成功下载这么多张，向界面发一次「已下载 X / 共 Y 张」
# （不用 100：用户手上就有 86 张一本的相册，100 一报全程一次都显示不出来；Qt 信号很轻，大相册也扛得住）
PROGRESS_STEP = 25

# 单张下载请求的总超时秒数（download_all 的 ClientTimeout 用它；超时失败的原因日志引用同一值，改这里两处自动同步）。
# 120→240（P1 落地后表内是真实下载时长）：大图满速下完也要约 190 秒，120 秒的表会把慢时段的大图下到
# 一半误杀；现在排队等坑位的时间不计入表内（P1 检票口在 download_photos_index），这顶帽子罩住的
# 已经是货真价实的单张下载时长，可以放心放宽
REQUEST_TIMEOUT = 240

# P2 挂死判死：连接连续这么多秒不吐一个字节就判超时（aiohttp 的 sock_read）。被限流挂死的连接 30 秒就让位，
# 池里的坑位流动起来、限流中途松口能立刻续上；正常传数据的照片字节一直在流，碰不到这条线；上面的总帽仍兜底
SOCK_READ_TIMEOUT = 30

# P2 建连判死：TCP 建连这么多秒还握不上手就判死（aiohttp 的 sock_connect，超时抛的 ServerTimeoutError
# 消息以「Connection timeout」开头，可与上面的挂死判死分开记原因）。被限流的轮里根本连不上的请求
# 10 秒就让位、整轮几十秒清场，不再整轮陪跑到总帽；正常时段建连只要零点几秒，碰不到这条线
SOCK_CONNECT_TIMEOUT = 10

# 并发坑位数（B6 的连接池 limit 与 P1 的排队信号量共用同一个值）：所有照片任务先在信号量上排队，
# 领到坑位才发请求——排队等坑位的时间不计入单张超时（过去 783 张一次性塞进 100 个坑、120 秒总闹钟
# 从入池就起表，没轮到坑位的排队干耗到点集体超时，真机 12-23 晚 88% 的失败是这么来的）
CONCURRENT_LIMIT = 100

# data 目录按 main.py 文件自身位置定位（C6）：不管从哪个目录启动程序，都读写项目自己的 data/，
# 不再依赖「启动时所在的目录」
BASE_DIR = os.path.dirname(os.path.realpath(__file__))
DATA_PATH = os.path.join(BASE_DIR, 'data')

# 下载失败清单文件（第二单）：自动重试＋重下问询循环跑完仍有失败时，把每条失败照片写进这个文件，
# 供用户点「否」后对照补下；同样按 main.py 自身位置定位，落在项目根目录
FAIL_FILE_PATH = os.path.join(BASE_DIR, '下载失败清单.txt')

# ---------- 照片身份证清洗与格式嗅探（第八单）----------
def clean_idcode(idcode):
    '''lloc/sloc 清洗（第八单用户拍板的混合式命名）：只保留字母数字 A-Za-z0-9，!、*、. 等符号一律剔除。
    确定性清洗——同一串每次洗出同一结果，保证同一张照片每次下载基础名一致；* 也是 Windows 非法文件名
    字符，剔掉后这套名字在 Win11 版也直接安全'''
    return re.sub(r'[^A-Za-z0-9]', '', idcode)


def sniff_ext(head):
    '''按文件头指纹认真实图片格式（第八单用户拍板「按真实格式落后缀」）：JPEG FF D8 FF→.jpg、
    PNG 89 50 4E 47→.png、GIF87a/GIF89a→.gif、RIFF????WEBP→.webp、BM→.bmp；一个都认不出保底 .png
    （与旧版后缀一致，真机上 783/783 实测全 JPEG，保底基本是摆设）。判定只看字节、纯确定性，
    同一张照片字节不变后缀永远不漂；头不足 12 字节时按已有字节判（RIFF 类头不够长自然落保底）'''
    if head[:3] == b'\xff\xd8\xff':
        return '.jpg'
    if head[:4] == b'\x89PNG':
        return '.png'
    if head[:6] in (b'GIF87a', b'GIF89a'):
        return '.gif'
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return '.webp'
    if head[:2] == b'BM':
        return '.bmp'
    return '.png'


# ---------- 照片列表解析（C3）----------
def parse_photo_jsonp(page):
    '''剥掉 JSONP 外壳，按字段名取每张照片的上传时间、身份证码和下载地址。

    解析成功返回 [(timepart, idcode, photourl), ...]，timepart 已按老格式把空格和冒号换成「-」；
    idcode 是清洗过的 lloc（空则用孪生的 sloc，双双为空则是 ''，由调用方兜底）；
    剥壳失败 / JSON 解析失败 / 需要的字段缺失时抛异常，由调用方退回老正则。
    '''
    start = page.find('(')
    end = page.rfind(')')
    if start == -1 or end <= start:
        raise ValueError('未找到 JSONP 外壳的括号')
    data = json.loads(page[start + 1:end])
    photo_list = data['data']['photoList']
    result = []
    for photo in photo_list:
        raw = photo['raw']
        url = photo['url']
        photourl = url if raw == '' else raw      # 与老正则同款取舍：raw 为空时用 url
        if not photourl:
            raise ValueError('raw 和 url 均为空')
        timepart = photo['uploadtime'].replace(' ', '-').replace(':', '-')
        if not timepart:
            raise ValueError('uploadtime 为空')
        # 照片身份证（第八单）：lloc 是 QQ 侧永久唯一码，空则用孪生的 sloc；双双为空交 write_url 记
        # 警告、get_photodata 退回「上传时间-座次号」老命名（兜底链的兜底，正常情况一步到位）
        idcode = clean_idcode(photo.get('lloc') or photo.get('sloc') or '')
        result.append((timepart, idcode, photourl))
    return result


def parse_photo_list_regex(page):
    '''老正则解析原样保留（C3 的退回路径），返回 [(timepart, idcode, photourl), ...]：
    idcode 用正则本就捕到的 lloc 组清洗而来（老正则没捕 sloc，这里与 JSON 路径一致走 clean_idcode）'''
    obj = re.compile(r'"lloc" : "(?P<lloc>.*?)".*?'
                     r'"name" : "(?P<name>.*?)".*?'
                     r'"raw" : "(?P<url>.*?)",.*?'
                     r'"uploadtime" : "(?P<time>.*?)",.*?'
                     r'"url" : "(?P<url1>.*?)",', re.S)
    # obj = re.compile(r'"raw" : "(?P<url>.*?)",.*?'
    #                  r'"rawshoottime" : "(?P<time>.*?)",.*?'
    #                  r'"url" : "(?P<url1>.*?)",', re.S)
    result = []
    for photo in obj.finditer(page):
        if photo.group('url') == '':
            photourl = photo.group('url1')
        else:
            photourl = photo.group('url')
        # 照片信息在文件中的命名（第八单）：上传时间只做清洗，身份证码从正则本就捕到的 lloc 组接出来
        timepart = photo.group('time').replace(' ', '-').replace(':', '-')
        idcode = clean_idcode(photo.group('lloc'))
        result.append((timepart, idcode, photourl))
    return result


# 自定义信号源对象类型，一定要继承自 QObject
class MySignals(QObject):
    # 定义一种信号，两个参数 类型分别是： QTextBrowser 和 字符串
    # 调用 emit方法 发信号时，传入参数 必须是这里指定的 参数类型
    text_print = Signal(str)
    set_enable = Signal(int)
    show_critical = Signal(str)
    nexttab = Signal(int)
    progress = Signal(int, int)    # 下载进度：(已成功张数, 总张数)
    ask_retry = Signal(int, int)   # 重下问询：(已成功张数, 仍失败张数)，UI 线程据此弹「是/否」框

# 实例化
global_ms = MySignals()

# 继承QWidget类，以获取其属性和方法
class MyWidget(QWidget):
    '''d定义UI的基础控件和自定义控件'''
    def __init__(self):
        #__init__为，初始化函数，会先执行
        super().__init__()
        # 设置界面为我们生成的界面
        self.ui = Ui_Form()
        self.ui.setupUi(self)
        self.tab1()
        self.tab2()
        self.tab3()
        # 设置默认显示的tab页
        self.ui.tabWidget.setCurrentIndex(0)
        # 自定义信号的处理函数，链接信号与槽
        global_ms.text_print.connect(self.print_to_textbrowser)
        global_ms.set_enable.connect(self.change_enable)
        global_ms.show_critical.connect(self.append_critical)
        global_ms.nexttab.connect(self.go_tab)
        global_ms.progress.connect(self.show_progress)
        global_ms.ask_retry.connect(self.answer_retry)

    def tab1(self):
        '''定义tab1中的控件属性和功能'''
        self.ui.tab_2.setEnabled(False)
        self.ui.tab_3.setEnabled(False)
        self.ui.textBrowser1_1.setText(
            '1、单个相册的照片数量不能超过1000！\n'
            '2、相册的总数不能超过40！\n'
            '3、存放的路径尽量为空目录\n'
            '4、只支持照片的下载，视频会被下载为预览图片！\n'
            '5、请保证该程序所在目录下的空间足够大！\n'
            '6、如果因网络原因下载终止，请重新运行此程序！\n'
            '7、照片数量较大的话，可能会被腾讯端屏蔽，可以多试几次'
        )
        self.ui.pushButton1_1.clicked.connect(self.next2)

    def tab2(self):
        '''定义tab2中的控件属性和功能'''
        self.ui.pushButton2_1.clicked.connect(self.selectfile)
        self.ui.pushButton2_2.clicked.connect(self.checkdata)

    def tab3(self):
        '''定义tab2中的控件属性和功能'''
        self.ui.textBrowser3_1.setText(
            '1、点击确认已读按钮后，会在Chrome浏览器中打开QQ空间登录页面\n'
            '2、在QQ空间登录页面中登录你的QQ，等待浏览器跳转至你的空间并完全加载后，再点击确认登录按钮\n'
            '3、点击确认登录后会开始下载相册，期间请不要关闭相关窗口\n')
        self.ui.pushButton3_2.setEnabled(False)
        self.ui.pushButton3_1.clicked.connect(self.loginUI)
        self.ui.pushButton3_2.clicked.connect(self.start_download)

    @decorate_log
    def print_to_textbrowser(self,text):
        '''自定义信号1的关联功能，用于向文本框中添加文本内容'''
        self.ui.textBrowser5_1.setText(text)
        self.ui.textBrowser5_1.ensureCursorVisible()  # ensureCursorVisible()用于确保光标可见
        # （C1 删掉了原来 failnum == 1 时弹错误框 + driver.quit + sys.exit 的老兜底：
        #   恰 1 张失败时行为与 ≥2 张完全一致——第五步显示完成文案、不弹错误框、不强制退出）

    @decorate_log
    def change_enable(self,num):
        '''自定义信号2的关联功能，用于改变控件的enable状态'''
        # fb.setEnabled(num)
        if num == 1:
            self.ui.pushButton3_2.setEnabled(True)
        else:
            self.ui.pushButton3_2.setEnabled(False)

    @decorate_log
    def append_critical(self,text):
        '''自定义信号3的关联功能，用于打开异常提示弹窗'''
        QMessageBox.critical(
            self.ui.tab_5,
            '错误',
            text)

    @decorate_log
    def go_tab(self, num):
        '''自定义信号4的关联功能，用于跳转tab页'''
        self.ui.tabWidget.setCurrentIndex(num)

    def show_progress(self, done, total):
        '''自定义信号5的关联功能：第四步页面上的那行静态文字改成实时下载进度「已下载 X / 共 Y 张」'''
        # 不挂 decorate_log：它每调用一次写 3 行日志，进度刷新频繁，会把日志刷满
        self.ui.label4_1.setText(f'正在下载中，请不要关闭窗口：已下载 {done} / 共 {total} 张')

    @decorate_log
    def answer_retry(self, done, failed):
        '''自定义信号6的关联功能（UI 线程）：自动重试跑完仍有失败时弹「是/否」问询（整个运行最多这一次，第六单），
        答复经 threading.Event 交回工作线程（工作线程此刻事件循环里没有别的活，阻塞等即可）'''
        answer = QMessageBox.question(
            self.ui.tab_5,
            '重下确认',
            f'成功 {done} 张，仍有 {failed} 张照片下载失败，是否重新下载这 {failed} 张？\n'
            f'失败清单已写入项目目录的「下载失败清单.txt」\n'
            f'点「是」后将自动反复重试直到完成，不再逐轮询问',
            QMessageBox.Yes | QMessageBox.No)
        self.retry_answer = (answer == QMessageBox.Yes)
        self.retry_event.set()

    def quit_driver(self):
        '''关闭登录用的浏览器；driver 不存在或已经死掉时静默跳过（C2/C4 共用的防御性关闭）'''
        try:
            driver = getattr(self, 'driver', None)
            if driver is not None:
                driver.quit()
        except Exception:
            pass    # driver 已死（比如浏览器被手动关掉）时不需要报错

    def closeEvent(self, event):
        '''用户关窗口时防御性关闭浏览器（C4）：driver 不存在或已死不报错，正常放行关闭'''
        self.quit_driver()
        event.accept()

    @decorate_log
    def next2(self):
        '''tab1中确认按钮关联的功能，用于跳转到tab2'''
        self.ui.tab_2.setEnabled(True)
        self.ui.tab_1.setEnabled(False)
        self.ui.tabWidget.setCurrentIndex(1)

    @decorate_log
    def selectfile(self):
        '''tab2中浏览按钮关联的功能，用于打开文件选择的弹窗'''
        self.albumPath = QFileDialog.getExistingDirectory(self.ui.tab_2, "选择存储路径")
        self.ui.lineEdit2_1.setText(self.albumPath)

    @decorate_log
    def checkdata(self):
        '''tab2中确认按钮关联的功能，用于检查文件是否选择，QQ账号是否填写'''
        if (self.ui.lineEdit2_1.text() == '') or (self.ui.lineEdit2_2.text() == ''):
            QMessageBox.critical(self.ui.tab_2,
                              '错误！',
                              f'请选择存储路径并填写你的QQ账号'
                              )
        else:
            self.ui.tab_2.setEnabled(False)
            self.ui.tab_3.setEnabled(True)
            self.ui.tabWidget.setCurrentIndex(2)

    @decorate_log
    def loginUI(self):
        '''tab3中确认已读按钮关联的功能，用于打开浏览器'''
        self.ui.pushButton3_1.setEnabled(False)
        self.usernum = self.ui.lineEdit2_2.text()
        self.driver = webdriver.Chrome()

        @decorate_log
        def threadFunc1():
            '''打开QQ空间登录页面'''
            # 通过Signal的emit触发执行 主线程里面的处理函数
            # emit参数和定义Signal的数量、类型必须一致
            # 调用登录函数
            self.login(self.usernum, self.driver)
            global_ms.set_enable.emit(1)

        # 创建线程在浏览器中打开QQ空间
        thread = Thread(target=threadFunc1)
        thread.start()

    # @decorate_log
    # def loginUI2(self,usernum):
    #     self.driver = webdriver.Chrome()
    #     # global drver
    #     self.login(usernum,self.driver)
    #     self.ui.pushButton3_2.setEnabled(True)

    @decorate_log
    def start_download(self):
        '''tab3中确认登录按钮关联功能，修改UI，实现照片下载流程'''
        QMessageBox.warning(
            self.ui.tab_3,
            '警告',
            '开始下载，请不要关闭当前窗口和浏览器窗口！！！')
        self.ui.pushButton3_2.setEnabled(False)
        self.ui.tabWidget.setCurrentIndex(3)
        self.neednum = 0    # 需要下载的数量
        self.downnum = 0    # 下载数量
        self.sucnum = 0     # 成功下载数量
        self.failnum = 0    # 失败下载数量
        self.totalnum = 0   # 本次要下载的总张数（读完 data/ 后确定，供第四步进度显示使用）

        @decorate_log
        def mainUI(usernum):
            '''实现照片下载流程'''
            # 启动自描述（M2）：Python/aiohttp 版本、照片和数据目录位置，翻日志第一行就有答案
            Logger.info(f'运行环境：Python {sys.version.split()[0]}、aiohttp {aiohttp.__version__}；'
                       f'照片保存到 {self.albumPath}；数据目录 {DATA_PATH}')
            # 删除data文件夹（C6：data 按文件自身位置定位，与启动目录无关）
            mkdir.del_dir(DATA_PATH)
            # 创建data文件夹
            mkdir.cret_dir(DATA_PATH)
            # Selenium 取列表 + 构建请求头 + 下载照片全部纳入同一个 try（C2）：
            # 取列表阶段出错同样会带上「下载失败！失败原因：...」报到界面，不再让工作线程静默死掉；
            # driver.quit() 统一放进 finally，任何退出路径都保证关浏览器
            try:
                # 获取动态加载后的空间相册代码
                self.get_page(self.driver)
                # print(self.page)
                # 获取cookie
                self.get_cookie(self.driver)
                # print(self.cookielist)
                self.driver.minimize_window()
                # 获取URL中的必要参数
                self.get_g_tk(self.driver)
                print(self.g_tk)
                # 从页面代码中提取相册的信息
                self.get_album_list(self.page)
                # 阶段切换时间戳（M1）：哪天页面改版解析出 0 本相册，日志一眼看出
                Logger.info(f'解析到 {len(self.list1)} 本相册')
                # print(self.list1)
                # 提取所有相册的URL
                self.get_url(self.list1, self.g_tk, usernum)
                # print(self.urllist)
                # 请求头带上真实浏览器的身份（B10）：UA 从登录用的 Chrome 里读出（Chrome 升级它自动跟着变），
                # Referer 在 get_page 切进相册框时已用 JS 读出；Chrome 正常访问从不发的 Upgrade 头删掉，
                # 留着它反而更像脚本
                self.user_agent = self.driver.execute_script('return navigator.userAgent')
                headers = {
                    "cookie": self.cookielist,
                    "User-Agent": self.user_agent,
                }
                if self.referer:
                    headers["Referer"] = self.referer
                # print(headers)
                self.headers = headers    # 下载协程从 self 上取请求头，不改协程函数签名
                # 取相册列表 + 下载照片：合并在同一个事件循环、同一个连接池里完成（B8）
                asyncio.run(self.download_all(self.urllist, headers, self.list1))
                # 流程终点（M1）：这行和界面跳转那行（go_tab 的装饰器日志）前后一对，UI 和工作线程谁慢谁快立判
                Logger.info(f'下载流程结束：成功 {self.sucnum} 张、失败 {self.failnum} 张')
                # 各相册「应下/实下」统计（第九单，用户需求：下完所有图片后在页面5按相册对账）：
                # 统计行逐条进日志（对账时界面和日志是同一份账），并接在收尾文案尾部、一次 emit 到第五步；
                # 原「下载完成！」两分支的文案一字未改，下载过程中页面5 不变
                stats_text = self.album_stats_text()
                for stats_line in stats_text.split('\n'):
                    Logger.info(f'相册下载统计：{stats_line}')
                global_ms.text_print.emit(self.final_message(stats_text))
                global_ms.nexttab.emit(4)
                # self.ui.textBrowser5_1.setText('下载完成！')
                # 跳转到tab5
                # self.ui.tabWidget.setCurrentIndex(4)
            # 二次拦截，防止除网络原因外导致的下载失败
            except Exception as e:
                exc_type, exc_value, exc_traceback_obj = sys.exc_info()
                traceback.print_exception(exc_type, exc_value, exc_traceback_obj, limit=5, file=sys.stdout)
                print(f'报错：{e}，下载失败，停止下载！')
                # 失败原因带上异常类型名和内容，直接显示到第五步和弹窗，不用再翻控制台找 traceback（str(e) 为空时至少显示类型名）
                reason = (f'下载失败！失败原因：{type(e).__name__}: {e}' if str(e)
                          else f'下载失败！失败原因：{type(e).__name__}')
                # 失败退出锚点（M3）：sys.exit 不被装饰器捕获（SystemExit 不是 Exception），
                # 没有这行日志会停在「开始执行mainUI」没下文，分不清「还在跑」还是「已经死了」
                Logger.error(f'下载流程异常终止，即将退出程序：{reason}')
                global_ms.nexttab.emit(4)
                # 界面上已经是"下载失败"就不再重复弹窗（原来是对「下载失败！」整串比较，文案变长后改为按开头判断，语义不变）
                if (self.ui.textBrowser5_1.toPlainText().startswith('下载失败')):
                    pass
                else:
                    global_ms.show_critical.emit(reason)
                    global_ms.text_print.emit(reason)
                    sys.exit()
                # global_ms.text_print.emit('下载失败！')
                # global_ms.nexttab.emit(4)
                # global_ms.show_critical.emit(f'失败原因：{ression}')
                # self.ui.tabWidget.setCurrentIndex(4)
                # QMessageBox.critical(
                #     self.ui.tab_5,
                #     '错误',
                #     f'报错：{ression}，下载失败，停止下载！')
                # self.ui.textBrowser5_1.setText('下载失败，停止下载')
                sys.exit()
            finally:
                # 任何退出路径（成功 / 失败 / SystemExit）都关浏览器（C2）；driver 不存在或已死时静默跳过
                self.quit_driver()
            # 清空缓存数据
            # mkdir.del_dir(DATA_PATH)

        # 下载线程标记为 daemon（C4）：主窗口关闭、Qt 退出后不会因为这个线程还挂着而退不干净
        thread = Thread(target=mainUI,
                        args=(self.usernum,),
                        daemon=True)
        thread.start()

    # 登录模块
    @decorate_log
    def login(self,usernum, driver):
        url = (f'https://user.qzone.qq.com/{usernum}/4')
        # driver.get 本身会等页面加载完才返回；这里不再固定 sleep(15)，
        # 打开登录页后立即亮起"确认登录"按钮，由用户登录完成后再点（B7）
        driver.get(url)

    # 获取cookie
    @decorate_log
    def get_cookie(self,driver):
        cookies = driver.get_cookies()
        self.cookielist = ';'.join([cookie['name'] + '=' + cookie['value'] for cookie in cookies])
        # return cookielist

    # 获取动态加载后的空间相册代码
    @decorate_log
    def get_page(self,driver):
        driver.set_window_size(480, 800)
        js = "window.scrollTo(0,document.body.scrollHeight)"
        # 执行JavaScript代码来控制浏览器滚动条的位置
        driver.execute_script(js)
        # 等相册 iframe 出现（最多 30 秒，页面一好就继续），替代原来的固定 sleep(5)（B7）
        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located((By.XPATH, '//*[@id="tphoto"]')))
        f1 = driver.find_element(by=By.XPATH, value='//*[@id="tphoto"]')
        driver.switch_to.frame(f1)
        # 等 iframe 内的文档加载完成（最多 30 秒），替代原来的固定 sleep(1)（B7）
        WebDriverWait(driver, 30).until(
            lambda d: d.execute_script('return document.readyState') == 'complete')
        # 相册框内的真实页面地址，留作下载请求的 Referer（B10）；
        # 注意：driver.current_url 返回的仍是外层页面地址，框内的地址必须用 JS 读
        self.referer = driver.execute_script('return location.href')
        # 获取动态加载后的页面代码
        self.page = driver.page_source
        # return page

    # 获取所有相册信息
    @decorate_log
    def get_album_list(self,page):
        page_text = BeautifulSoup(page, "html.parser")
        album_list = page_text.find_all('div', class_="bg bor3 mod-album js-album-item js-album-transition")
        self.list1 = [] #存放所有相册信息
        for albums in album_list:
            # 获取相册ID、相册名称、相册照片总数
            id, name, num = albums.get('data-id'), albums.get('data-name'), albums.get('data-total')
            datalist = []   # 临时存放相册信息
            if (int(num) > 500):    # 处理相册照片数量大于500的
                # 将单个相册信息存放在datalist中，先存放500条，再将多出的存放在新的记录中
                datalist.extend([id, name, 500])
                # 将单个相册信息存放在总的相册信息列表中
                self.list1.append(datalist)
                # 清空临时列表
                datalist = []
                # 计算除去500后的照片数量
                num = int(num) - 500
            datalist.extend([id, name, num])
            self.list1.append(datalist)
        # return list1

    # 处理URL中的必要信息
    @decorate_log
    def get_g_tk(self,driver):
        self.g_tk = driver.execute_script('return QZONE.FP.getACSRFToken()')
        # return g_tk

    # 处理所有相册的URL
    @decorate_log
    def get_url(self,lists, g_tk, usernum):
        self.urllist = []   # 存放所有相册的URL
        olddata = [0]
        for data in lists:
            if (data[0] == olddata[0]):
                # 判断当前相册信息是否为上一个相册的补充，即与上一个相册名称相同，是超过500条照片的相册，当照片数量超过500时，URL发生变化
                url = (
                            "https://h5.qzone.qq.com/proxy/domain/photo.qzone.qq.com/fcgi-bin/cgi_list_photo?g_tk=%s&callback=shine0_Callback&t=826272405&mode=0&idcNum=4&hostUin=%s&topicId=%s&noTopic=0&uin=%s&pageStart=500&pageNum=%d&skipCmtCount=0&singleurl=1&batchId=&notice=0&appid=4&inCharset=utf-8&outCharset=utf-8&source=qzone&plat=qzone&outstyle=json&format=jsonp&json_esc=1&question=&answer=&callbackFun=shine0&_=1668081263010" % (
                    g_tk, usernum, data[0], usernum, int(data[2])))
            else:
                url = (
                            "https://h5.qzone.qq.com/proxy/domain/photo.qzone.qq.com/fcgi-bin/cgi_list_photo?g_tk=%s&callback=shine0_Callback&t=826272405&mode=0&idcNum=4&hostUin=%s&topicId=%s&noTopic=0&uin=%s&pageStart=0&pageNum=%d&skipCmtCount=0&singleurl=1&batchId=&notice=0&appid=4&inCharset=utf-8&outCharset=utf-8&source=qzone&plat=qzone&outstyle=json&format=jsonp&json_esc=1&question=&answer=&callbackFun=shine0&_=1668081263010" % (
                    g_tk, usernum, data[0], usernum, int(data[2])))
            self.urllist.append(url)
            olddata = data
        # return urllist

    # 将所有相册信息写入文件中
    # @decorate_log
    async def write_url(self,url, headers, list1, session):
        async with session.get(url, headers=headers, verify_ssl=False) as resp:
            async with aiofiles.open(f'{DATA_PATH}/{list1[1]}data.txt', mode='a+') as f:
                page = await resp.text()
                # print(page)
                if list1[1] == "自古华山一条路":
                    print("123123123")
                else:
                    pass
                # 解析照片列表（C3）：优先剥 JSONP 外壳按字段名取值；
                # 任何一步出问题（剥壳失败 / JSON 解析失败 / 字段缺失）自动退回老正则并打一行警告，
                # 最坏情况 = 跟原来的行为一模一样，不会更坏
                try:
                    photos = parse_photo_jsonp(page)
                except Exception as jsonp_err:
                    Logger.warning(f'相册「{list1[1]}」JSONP 字段解析未成功，退回原正则解析：{jsonp_err}')
                    photos = parse_photo_list_regex(page)

                pto_num = 0
                for timepart, idcode, photourl in photos:
                    pto_num += 1
                    self.neednum += 1   # 需要下载的照片数量+1
                    # 第八单混合式命名：基础名 = 上传时间-lloc（lloc 清洗成纯字母数字，!、* 等符号剔除）。
                    # lloc 是 QQ 侧永久身份证，相册怎么增删重排、跑多少次，同一张照片基础名永远一致；
                    # lloc/sloc 双空的张先写裸上传时间进清单，由 get_photodata 退回「上传时间-座次号」老命名
                    if not idcode:
                        Logger.warning(f'相册「{list1[1]}」有照片 lloc/sloc 均为空，'
                                       f'该张退回「上传时间-座次号」老命名')
                    base = f'{timepart}-{idcode}' if idcode else timepart
                    photo = ("%s %s %s\n" % (base, photourl, list1[1]))
                    await f.write(photo)
                print(f"{list1[1]}' '{pto_num}'")
    # 一个事件循环、一个连接池：先取所有相册的照片列表，再下载全部照片（B6 + B8）
    async def download_all(self, urllist, headers, list1):
        # 并发上限 100：macOS 上 Python 默认事件循环基于 select()，有 1024 个文件描述符的硬上限，
        # 原来写的 limit=1000 一旦真生效会直接报 "filedescriptor out of range in select()" 而崩掉
        connector = aiohttp.TCPConnector(limit=CONCURRENT_LIMIT)
        # P1 检票口：照片任务先在信号量上排队领坑位、领到才发请求（download_photos_index 里 async with 它），
        # 排队等坑位的时间不计入单张超时；坑位数与连接池 limit 同一个常量，信号量放行的请求数不超过
        # 连接池容量，连接池里永远有现成坑位、不会再排第二道队
        self.download_sem = asyncio.Semaphore(CONCURRENT_LIMIT)
        # P2：sock_read=连续 SOCK_READ_TIMEOUT 秒不吐字节就判死（挂死连接让位，坑位流动起来）；
        # sock_connect=建连 SOCK_CONNECT_TIMEOUT 秒不通即判死（连不上的快速清场，不整轮陪死等）；total 总帽保留兜底
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT, sock_read=SOCK_READ_TIMEOUT,
                                        sock_connect=SOCK_CONNECT_TIMEOUT)
        # 这两个参数原来定义了但没传进 ClientSession，实际一直是 aiohttp 默认值（limit=100、total=300s）；现在真正传进去（B6）
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            # 连接池就绪（M1）：并发上限与超时配置进日志，之后出问题能对上当时用的什么参数
            Logger.info(f'并发 {CONCURRENT_LIMIT}、单请求总超时 {REQUEST_TIMEOUT}s、建连 {SOCK_CONNECT_TIMEOUT}s 不通判死、'
                        f'连续 {SOCK_READ_TIMEOUT}s 无响应判死，开始取相册列表（{len(urllist)} 个请求）')
            # 取列表和下载照片两步共用上面这个 session：第二步开始时连接池里已有现成连接，省掉一轮 TCP+TLS 握手
            await self.get_photo(urllist, headers, list1, session)
            print(self.neednum)
            await self.get_photodata(session)

    # 请求所有相册的信息
    # @decorate_log
    async def get_photo(self,urllist, headers, list1, session):
        task = []
        i = 0
        for url in urllist:
            task.append(asyncio.create_task(self.write_url(url, headers, list1[i], session)))
            i += 1
        # asyncio.wait 不会抛出子任务里的异常，某本相册的列表请求失败会被静默吞掉；
        # 改用 gather 收集每个任务的结果，把失败的相册报出来（协程并发本身不变，仍是同时发起、全部等待）
        results = await asyncio.gather(*task, return_exceptions=True)
        failed = []
        for i, result in enumerate(results):
            if isinstance(result, BaseException):
                album_name = list1[i][1] if i < len(list1) else f'第{i + 1}个'
                failed.append(f'「{album_name}」：{result}')
                Logger.error(f'相册「{album_name}」的照片列表请求失败，该相册将被跳过：{result}')
        # 取列表完成（M1）：成功/失败本数各记一行进日志（0 失败也照记）
        Logger.info(f'取相册列表完成：成功 {len(urllist) - len(failed)} 本 / 失败 {len(failed)} 本')
        if failed:
            global_ms.text_print.emit(
                f'有 {len(failed)} 本相册的照片列表获取失败，这些相册会被跳过：\n' + '\n'.join(failed))

    # 下载照片并保存
    # @decorate_log
    async def download_photos(self,photolist, session):
        if self.failnum >0: # 先判断失败数，有失败直接PASS
            pass
        else:
            async with session.get(url=photolist[1], verify_ssl=False) as resp:
                if not (os.path.exists(f'{self.albumPath}/{photolist[2]}/')):
                    os.mkdir(f'{self.albumPath}/{photolist[2]}/')
                # print(photolist[2])
                async with aiofiles.open(f'{self.albumPath}/{photolist[2]}/{photolist[0]}', mode='xb') as f:
                    # await f.write(await resp.content.read())

                    '''下面这段代码会导致多个报错弹窗出现'''
                    try:
                        self.downnum += 1
                        # print(f'下载数为{self.downnum}')
                        await f.write(await resp.content.read())
                        self.sucnum += 1
                        print(f'成功数为{self.sucnum}')
                    except Exception as ression:
                        print(f'下载失败，停止下载！\n{ression}')
                        self.failnum += 1
                        print(f'失败数为{self.failnum}')
                        # 失败后直接PASS，不再浪费时间请求和处理失败的后续
                        pass

    def record_fail(self, photo_list, reason):
        '''单张下载失败时记录原因（只加记录，不动任何下载/重试逻辑）：
        控制台一行（文件名+原因）、当天日志一行（对齐失败清单的「文件名 | 地址 | 相册」格式，再接原因）；
        原因按「相册名/文件名」存入 self.fail_reasons，重试再失败覆盖同键，跨重试轮累计每张最近一次的原因'''
        self.fail_reasons[(photo_list[2], photo_list[0])] = reason
        print(f'下载失败：{photo_list[0]}，失败原因：{reason}')
        Logger.error(f'下载失败：{photo_list[0]} | {photo_list[1]} | 相册：{photo_list[2]} | 失败原因：{reason}')

    def write_fail_file(self):
        '''把当前仍失败的照片清单写进项目根目录的「下载失败清单.txt」（每次问询前刷新覆盖）：
        每行「文件名 | 地址 | 相册 | 失败原因：xxx」，原因取 self.fail_reasons 里该张最近一次的记录'''
        with open(FAIL_FILE_PATH, mode='w', encoding='utf-8') as f:
            for fail_photo in self.fail_photolist:
                reason = self.fail_reasons.get((fail_photo[2], fail_photo[0]), '未知原因')
                f.write(f'{fail_photo[0]} | {fail_photo[1]} | 相册：{fail_photo[2]} | 失败原因：{reason}\n')

    def ask_retry(self):
        '''自动重试跑完仍有失败时，经信号请 UI 线程弹「是/否」问询，阻塞等答复（Event，不忙等占 CPU）；
        点「否」返回 False 结束问询循环；用户直接关窗口时（下载线程是 daemon）进程照常退出，这里不会再返回'''
        self.retry_event = Event()
        self.retry_answer = False
        # 问询弹窗起止（M1）：弹窗几点发出、用户几点答复「是/否」，等了多久白纸黑字
        Logger.info(f'重下问询弹窗已发出（成功 {self.sucnum} 张、仍失败 {self.failnum} 张），等待用户答复')
        global_ms.ask_retry.emit(self.sucnum, self.failnum)
        self.retry_event.wait()
        Logger.info('用户答复：' + ('是，重下' if self.retry_answer else '否，结束'))
        return self.retry_answer

    def album_stats_text(self):
        '''各相册「应下/实下」统计文本（第九单，用户需求：全部下载结束后在页面5按相册对账）：
        应下＝当次从 QQ 抓回名单里该相册的照片总数；实下＝本次运行该相册成功转正（os.replace 完成）
        的张数——重试轮和持续重试救回的同样计入，同名覆盖照常计成功；每相册一行、末行合计。
        行序跟第一步抓回的相册顺序（list1；超 500 张的相册在 list1 里占两条、按名去重并成一行，
        与它们共用同一份名单 txt 和同一个下载目录的既有行为一致）；名单里若有 list1 之外的相册名
        （防御分支，正常不会发生）按名单序补在后面；相册列表请求失败被跳过的相册不进名单、不显示
        （取列表阶段已另行报告过），名单为空的相册同理不占行'''
        order = []
        for album_info in self.list1:
            if album_info[1] not in order:
                order.append(album_info[1])
        for album_name in self.album_need:
            if album_name not in order:
                order.append(album_name)
        lines = []
        for album_name in order:
            need = self.album_need.get(album_name, 0)
            if not need:
                continue
            lines.append(f'{album_name}：应下 {need} 张，实际下载 {self.album_suc.get(album_name, 0)} 张')
        lines.append(f'合计：应下 {sum(self.album_need.values())} 张，'
                     f'实际下载 {sum(self.album_suc.values())} 张')
        return '\n'.join(lines)

    def final_message(self, stats_text):
        '''第五步收尾文案（第九单）：原两分支文案一字未改、统计接在尾部——仍有失败时
        「下载完成！成功 X 张，仍有 Y 张照片下载失败（详见日志和「下载失败清单.txt」）」（此时重下
        问询循环已结束、用户点了「否」，最终失败清单同步在日志和项目根目录的清单文件里），全救回时
        「下载完成！」；统计行另由 mainUI 逐条写日志，界面和日志是同一份账'''
        if self.failnum:
            return (f'下载完成！成功 {self.sucnum} 张，'
                    f'仍有 {self.failnum} 张照片下载失败（详见日志和「下载失败清单.txt」）。\n{stats_text}')
        return f'下载完成！\n{stats_text}'

    # 下载照片并保存,方式2，传参不同，根据列表下标索引
    # @decorate_log
    async def download_photos_index(self, photo_list, session):
        # P1 检票口：先领坑位再发请求——排队等坑位的时间不计入单张超时（ClientTimeout 的 total 表从
        # session.get 发起才开始走，await 在信号量上的任务一个字节都没发、闹钟也没起）。坑位数与连接池
        # limit 同一个常量 CONCURRENT_LIMIT，信号量放行的请求数不超过连接池容量，连接池里永远有现成坑位、
        # 不会再排第二道队；整段都在 async with 里，任何出口（预检不收/三种超时/其他异常）都保证放行坑位
        async with self.download_sem:
            try:
                # raise_for_status=True：404/403 等错误响应直接抛异常走失败分支，不再把错误页当照片存盘；
                # 带上 mainUI 里构建的浏览器请求头（B10），下载请求和真实 Chrome 发的一样
                async with session.get(url = photo_list[1], verify_ssl=False, raise_for_status=True,
                                       headers=self.headers) as resp:
                    self.downnum += 1
                    # 预检：响应头已给出长度且小于 3000 字节（且不是"说说和日志相册"），直接判失败，不开文件
                    length = resp.content_length
                    if length is not None and length < 3000 and photo_list[2] != "说说和日志相册":
                        self.failnum += 1
                        self.fail_photolist.append(photo_list)  # 将失败的照片信息添加进入失败列表
                        self.record_fail(photo_list, f'响应头长度仅 {length} 字节（<3000，疑似错误页）')
                        return
                    if not (os.path.exists(f'{self.albumPath}/{photo_list[2]}/')):
                        os.mkdir(f'{self.albumPath}/{photo_list[2]}/')
                    # 原子落盘（用户批的「写完才转正」）：先写「基础名.part」临时件，整张下完、过了下面的校验
                    # 才 os.replace 转成正式名——同目录改名是原子的，崩溃/断流留不下半截假照片；失败只删 .part，
                    # 盘上已有的旧正式照片一个字节不动（旧版失败路径删正式文件的坑到此废除）；正式名已存在时
                    # 转正直接覆盖，照旧每次全量重下，不做任何「盘上有就不下」的跳过
                    base_path = f'{self.albumPath}/{photo_list[2]}/{photo_list[0]}'
                    part_path = base_path + '.part'
                    # 流式写盘（B5）：每收到 64KB 就写 64KB，不再把整张照片读进内存；文件内容与整张读写完全一致。
                    # 真实格式嗅探（第八单）：头 12 字节攒够就按文件头指纹定后缀（sniff_ext：五种格式＋保底 .png），
                    # 攒下的头原样落盘、字节一个不多不少；判定确定性保证同一张照片后缀永远不漂
                    written = 0
                    ext = ''      # 嗅探出的真实后缀；空串 = 还没攒够 12 字节头部
                    head = b''    # 头部攒积区（嗅探最多需要 12 字节：RIFF????WEBP）
                    try:
                        async with aiofiles.open(part_path, mode='wb') as f:
                            async for chunk in resp.content.iter_chunked(64 * 1024):
                                if not ext:
                                    head += chunk
                                    if len(head) >= 12:
                                        ext = sniff_ext(head)
                                        await f.write(head)
                                        written += len(head)
                                        head = b''
                                else:
                                    await f.write(chunk)
                                    written += len(chunk)
                            if not ext:   # 整张都没攒满 12 字节（必然后检不过）：照常落盘计数，参与校验
                                ext = sniff_ext(head)
                                await f.write(head)
                                written += len(head)
                                head = b''
                    except Exception:
                        # 下载中途断连/超时：删掉半截临时件，再把异常交给外层统一记入失败清单（走 A 组的重试链路）
                        if os.path.exists(part_path):
                            os.remove(part_path)
                        raise
                    # 后检：响应头没给长度时，按实际写入字节数做同样的 3000 字节检查，不合格的临时件不转正、直接删
                    if written < 3000 and photo_list[2] != "说说和日志相册":
                        if os.path.exists(part_path):
                            os.remove(part_path)
                        self.failnum += 1
                        self.fail_photolist.append(photo_list)  # 将失败的照片信息添加进入失败列表
                        self.record_fail(photo_list, f'实际只下到 {written} 字节（<3000，疑似错误页）')
                    else:
                        # 校验过了才转正：基础名＋嗅探出的真实后缀，正式名要么不存在、要么被完整的新照片覆盖
                        os.replace(part_path, base_path + ext)
                        self.sucnum += 1
                        # 按相册累计实下数（第九单）：与 sucnum 同点位同步递增——重试救回、持续重试救回、
                        # 同名覆盖照常计成功；只加一个字典计数，不动任何下载判定
                        self.album_suc[photo_list[2]] = self.album_suc.get(photo_list[2], 0) + 1
                        # 每成功 PROGRESS_STEP 张向界面报一次进度（重试轮里成功的同样计入 sucnum，X 只增不减）
                        if self.sucnum % PROGRESS_STEP == 0:
                            global_ms.progress.emit(self.sucnum, self.totalnum)
                        print(f'成功数为{self.sucnum}')
            except asyncio.exceptions.TimeoutError as ex:
                self.failnum += 1
                self.fail_photolist.append(photo_list)  # 将失败的照片信息添加进入失败列表
                # 三种超时分开记（P2）：建连判死（SOCK_CONNECT_TIMEOUT 秒握不上手）与挂死判死（连续
                # SOCK_READ_TIMEOUT 秒不吐字节）都是 aiohttp 抛的 ServerTimeoutError——本分支接的
                # asyncio.TimeoutError 的子类——区别在自带消息：建连那类是「Connection timeout to host ...」，
                # 挂死那类是「Timeout on reading data from socket」（3.8.3 源码原文，实测核实），拿消息前缀分流；
                # 两者之外的 TimeoutError 就是总帽 REQUEST_TIMEOUT 秒到点，排查时一眼分清是哪种
                if isinstance(ex, aiohttp.ServerTimeoutError):
                    if str(ex).startswith('Connection timeout'):
                        self.record_fail(photo_list, f'请求超时（建连 {SOCK_CONNECT_TIMEOUT} 秒不通）')
                    else:
                        self.record_fail(photo_list, f'请求超时（连续 {SOCK_READ_TIMEOUT} 秒无响应）')
                else:
                    # 总超时秒数引用 REQUEST_TIMEOUT 常量（download_all 的 ClientTimeout 用的是同一个值）
                    self.record_fail(photo_list, f'请求超时（总超时 {REQUEST_TIMEOUT} 秒）')
                # print(f'失败数为{self.failnum}')
                # print(f"The request to '{photo_list[0]}'  '{photo_list[1]}'  '{photo_list[2]}' has been timed out after waiting for too long.")
                return False

            except Exception as ex:
                self.failnum += 1
                self.fail_photolist.append(photo_list)  # 将失败的照片信息添加进入失败列表
                # aiohttp raise_for_status 抛的 ClientResponseError 自带 403/404 状态码，正好覆盖「被拒」场景
                self.record_fail(photo_list, f'{type(ex).__name__}: {ex}')

                # print(f"Some other errors happened during fetching the photo '{photo_list[0]}'  '{photo_list[1]}'  '{photo_list[2]}': {str(ex)}.")
                return False

    async def _download_with_retries(self, session, photos):
        '''跑一批照片的下载＋自动重试（第二单把原来的首轮+重试段提取成公共段）：
        并发下载 photos 这批，之后失败的照片自动重试 MAX_RETRY_ROUND 轮；
        跑完后本批仍失败的留在 self.fail_photolist、张数在 self.failnum（沿用每轮置 0 重计的现有语义）'''
        task = []
        for each in photos:
            # task.append(asyncio.create_task(self.download_photos(each, session)))
            task.append(asyncio.create_task(self.download_photos_index(each, session)))
        await asyncio.wait(task)
        # draftlist = self.photoslist[0]
            # photoslist = [] # 下载完一个相册后，将相册列表置空，开始下载下一个相册

        # 失败的照片最多重试 MAX_RETRY_ROUND 轮；
        # 轮数用完仍失败的留在 fail_photolist（失败清单），由调用方收尾时逐条写入日志，不再无限重试
        for round_no in range(MAX_RETRY_ROUND):
            if not self.failnum:   # 没有失败项，无需重试
                break
            # 重试轮起止（M1）：每轮的开始张数、救回数、用时进日志，哪轮慢了一目了然
            round_start = time.monotonic()
            round_failnum = self.failnum    # 本轮开始时的失败张数，轮末据此算救回数
            Logger.info(f'第 {round_no + 1} 轮重试开始：{self.failnum} 张')
            # print(f'{self.failnum,}\n{self.albumPath}/{draftlist[2]}/') # {photolist[2]}这个报错，检查一下
            self.failnum = 0    # 将失败数置空，开始重新下载
            self.photoslist = []  # 将相册列表置空，准备存放失败的照片信息
            self.photoslist = self.fail_photolist   # 存放失败的照片信息
            self.fail_photolist = []  # 将失败的相册列表置空

            # 重试同样复用传入的 session / 连接池
            task = []
            for each in self.photoslist:
                # task.append(asyncio.create_task(self.download_photos(each, session)))
                task.append(asyncio.create_task(self.download_photos_index(each, session)))
            await asyncio.wait(task)
            Logger.info(f'第 {round_no + 1} 轮重试结束：救回 {round_failnum - self.failnum} 张、'
                        f'仍失败 {self.failnum} 张、用时 {time.monotonic() - round_start:.1f} 秒')

    # 提取照片信息
    # @decorate_log
    async def get_photodata(self, session):
        dirlist = os.listdir(DATA_PATH)
        self.photoslist = [] # 存放所有照片信息
        self.fail_photolist = [] # 存放所有失败照片信息
        self.fail_reasons = {}  # 存放每张失败照片最近一次的失败原因，键为 (相册名, 文件名)，跨重试轮累计
        # 删掉上次运行遗留的失败清单文件（它是本功能的运行产物，先清场再开始本轮；只删这一个文件）
        try:
            os.remove(FAIL_FILE_PATH)
        except FileNotFoundError:
            pass
        # 顺手清掉上次运行留下的 .part 半截临时件（原子落盘的运行产物：正常失败路径当场就删了，这里兜的
        # 是进程被强杀/崩溃那一类残留）。只清下载目标目录里的 *.part，正式照片和其他目录一概不碰
        for dirpath, _dirnames, filenames in os.walk(self.albumPath):
            for filename in filenames:
                if filename.endswith('.part'):
                    try:
                        os.remove(os.path.join(dirpath, filename))
                    except FileNotFoundError:
                        pass
        # 读取data文件夹下所有文件信息，并过滤掉不是txt的文件
        for dirone in dirlist:
            if ('.txt' not in dirone):  # 遍历每个txt文件
                continue
            with open(f'{DATA_PATH}/{dirone}', mode='r', encoding='utf-8') as f:
                photolist = []  # 存放一条照片信息
                num = 1
                for line in f.readlines():  # 读取txt文件的每一行
                    linelist = line.split(' ', 2)  # 以空格切割，最多切 2 次，保证第 3 段（相册名）里的空格不被拆开
                    # 第八单：清单行第 1 段就是基础名（上传时间-lloc，内部无空格），不再拼座次号和 .png 后缀；
                    # lloc/sloc 双空的张写进来的是裸上传时间（恰好 6 段数字、5 个连字符），按老命名退回
                    # 「上传时间-座次号」；正常张必带 idcode 段（至少第 7 段），不会误判成裸时间
                    base = linelist[0].strip()
                    if re.fullmatch(r'\d+-\d+-\d+-\d+-\d+-\d+', base):
                        base = f'{base}-{num}'
                    num += 1
                    # 存放单条照片信息：照片基础名（无后缀，真实后缀由下载时的文件头嗅探定） 照片下载URL 所在相册名称
                    photolist.extend([base, linelist[1], linelist[2].strip()])
                    self.photoslist.append(photolist)
                    photolist = []
            # print(f"'{dirone}' nums is '{num}'")

        # 总张数必须在建任务之前记下来：后面重试时 photoslist 会被替换成失败清单、结束时还会被清空
        # （不用 neednum：它是取列表阶段的计数，用户删过 txt 后会偏大）
        self.totalnum = len(self.photoslist)
        global_ms.progress.emit(0, self.totalnum)    # 先把总数亮出来，用户马上知道这趟要下多少张
        Logger.info(f'共 {self.totalnum} 张照片开始下载')
        # 各相册「应下」数（第九单）：按本轮完整名单逐相册计数（photoslist 第 3 段是相册名；同名相册——
        # 含超 500 张相册的分页——并成一行，与它们共用同一份名单 txt 和同一个下载目录的既有行为一致）。
        # 必须赶在 photoslist 被重试轮替换成失败清单之前记，此刻它还是完整名单；「实下」数 self.album_suc
        # 置空待计，由 download_photos_index 在转正点逐张累计，album_stats_text 汇总两者
        self.album_need = {}
        for _base, _url, album_name in self.photoslist:
            self.album_need[album_name] = self.album_need.get(album_name, 0) + 1
        self.album_suc = {}

        # 首轮下载＋自动重试 MAX_RETRY_ROUND 轮（原段提取为 _download_with_retries 公共段）
        await self._download_with_retries(session, self.photoslist)

        # 重下问询循环（第二单；第六单改为整个运行最多问一次）：自动重试跑完仍有失败时，先把仍失败的清单
        # 落进「下载失败清单.txt」，再问用户一次是否重下这批；答「是」进入持续重试模式——以当前失败清单为
        # 下一批再跑「下载＋自动重试」（与首轮机制完全一致），这批跑完仍有失败就自动接着下一批继续，
        # 不再弹窗不再询问，直到全部救回（此时删掉失败清单文件、走正常收尾）；答「否」立即停手，
        # 清单留在盘上供下次补下。持续重试中途想停就是直接关窗口（下载线程是 daemon，进程照常退出）
        retry_asked = False
        auto_retry_forever = False    # 点过一次「是」后置真：后续批次自动开跑，不再问询
        while self.failnum:
            retry_asked = True
            self.write_fail_file()
            if not auto_retry_forever:
                # 整个运行只问这一次（第六单）：答「否」走下面的收尾；答「是」置自动模式后不再进这段
                if not self.ask_retry():
                    break    # 点「否」：不再重下，走下面的收尾
                auto_retry_forever = True
            # 点了「是」（或已在自动模式）：当前失败清单作下一批（顺序沿用原重试轮的语义）
            self.failnum = 0    # 将失败数置空，开始重新下载
            self.photoslist = list(self.fail_photolist)  # 存放失败的照片信息
            self.fail_photolist = []  # 将失败的相册列表置空
            await self._download_with_retries(session, self.photoslist)
            # 本批结束同样无条件补发最终进度，第四步实时看到「已下载 X / 共 Y」里的 X 往上爬
            global_ms.progress.emit(self.sucnum, self.totalnum)
        if retry_asked and not self.failnum:
            # 问询循环里全部救回：清单文件里都是旧失败，删掉
            try:
                os.remove(FAIL_FILE_PATH)
            except FileNotFoundError:
                pass

        # 重试轮数用完仍有失败的：把最终失败清单逐条写入日志（界面上的失败张数由 mainUI 在"下载完成"时一并报告）
        if self.failnum:
            Logger.error(f'已重试 {MAX_RETRY_ROUND} 轮，仍有 {self.failnum} 张照片下载失败，已跳过，最终清单如下：')
            for fail_photo in self.fail_photolist:
                Logger.error(f'  下载失败：{fail_photo[0]} | {fail_photo[1]} | 相册：{fail_photo[2]}')
            # 按原因分组收尾汇总（原因字符串原样分组，不预定义类目），各分类之和 = 最终失败数
            reason_count = {}
            for fail_photo in self.fail_photolist:
                reason = self.fail_reasons.get((fail_photo[2], fail_photo[0]), '未知原因')
                reason_count[reason] = reason_count.get(reason, 0) + 1
            summary = '；'.join(
                f'{reason} ×{count}' for reason, count in
                sorted(reason_count.items(), key=lambda kv: (-kv[1], kv[0])))
            Logger.error(f'失败原因汇总（共 {self.failnum} 张）：{summary}')
        self.photoslist = []  # 下载完一个相册后，将相册列表置空，开始下载下一个相册
        # 收尾无条件补发一次最终进度：最终成功数不是 PROGRESS_STEP 的倍数时（比如 86 张停在 75），
        # 第四步也能如实显示最终的「已下载 X / 共 Y 张」（有失败时 X < Y 同样如实显示）
        global_ms.progress.emit(self.sucnum, self.totalnum)

# 程序入口
if __name__ == "__main__":
    # 初始化QApplication，界面展示要包含在QApplication初始化之后，结束之前
    app = QApplication(sys.argv)

    # 初始化并展示我们的界面组件
    window = MyWidget()
    window.show()

    # 结束QApplication
    sys.exit(app.exec())